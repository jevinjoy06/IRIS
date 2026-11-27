// Time-multiplexed 2-layer MLP (40 -> 64 -> 2) that FITS the XC7A35T.
//
// Functionally identical to nn_2layer (same ReLU + 16-bit saturation between
// layers, same 32-bit logits, same argmax), but instead of instantiating
// IN*HIDDEN = 2560 parallel MAC units (2560 DSPs + 41k weight flip-flops, far
// beyond the Artix-7 35T's 90 DSPs / 41.6k FFs) it uses ONE multiply-accumulate
// and reads weights from two ROMs that Vivado maps to block RAM.
//
// Latency: IN*HIDDEN + HIDDEN*CLASSES = 2560 + 128 = 2688 MAC cycles plus a few
// pipeline cycles (~27 us at 100 MHz), far inside a 10-20 ms audio frame.
//
// Interface mirrors nn_2layer minus the weight buses (weights live in ROM):
//   start        pulse 1 cycle to begin (ignored while busy)
//   x_in         input vector, x[r] at x_in[r*DATA_WIDTH +: DATA_WIDTH]; must be
//                held stable until valid_out
//   valid_out    one-cycle pulse when logits_out / argmax_class are valid
// ROM layout is row-major like the .mem files from hardware/ml/quantize.py:
//   W1[r][c] at r*HIDDEN_SIZE + c,  W2[r][c] at r*CLASSES + c

`default_nettype none

module nn_seq #(
    parameter IN_FEATURES = 40,
    parameter HIDDEN_SIZE = 64,
    parameter CLASSES     = 2,
    parameter DATA_WIDTH  = 16,
    parameter ACC_WIDTH   = 32,
    parameter WEIGHT_FILE_W1 = "rtl/weights/w1.mem",
    parameter WEIGHT_FILE_W2 = "rtl/weights/w2.mem",
    // Optional trained-network extensions (defaults keep the original behaviour,
    // bit-identical to nn_2layer):
    //   USE_BIAS = 1: add 32-bit biases (b1.mem / b2.mem, one 8-hex-digit word per
    //                 line) to the accumulators
    //   SHIFT1       arithmetic right shift of the layer-1 accumulator before
    //                 ReLU + 16-bit saturation (hidden = clip(acc1 >>> SHIFT1))
    parameter USE_BIAS = 0,
    parameter SHIFT1   = 0,
    parameter BIAS_FILE_B1 = "rtl/weights/b1.mem",
    parameter BIAS_FILE_B2 = "rtl/weights/b2.mem"
)(
    input  wire clk,
    input  wire rst_n,
    input  wire start,
    input  wire [(IN_FEATURES*DATA_WIDTH)-1:0] x_in,
    output wire [(CLASSES*ACC_WIDTH)-1:0]      logits_out,
    output wire [$clog2(CLASSES)-1:0]          argmax_class,
    output reg                                 valid_out
);

    // ---- weight ROMs (inferred as block RAM) -------------------------------
    (* rom_style = "block" *) reg signed [DATA_WIDTH-1:0] w1_rom [0:IN_FEATURES*HIDDEN_SIZE-1];
    (* rom_style = "block" *) reg signed [DATA_WIDTH-1:0] w2_rom [0:HIDDEN_SIZE*CLASSES-1];
    reg signed [ACC_WIDTH-1:0] b1_rom [0:HIDDEN_SIZE-1];
    reg signed [ACC_WIDTH-1:0] b2_rom [0:CLASSES-1];
    integer bi;
    initial begin
        $readmemh(WEIGHT_FILE_W1, w1_rom);
        $readmemh(WEIGHT_FILE_W2, w2_rom);
        for (bi = 0; bi < HIDDEN_SIZE; bi = bi + 1) b1_rom[bi] = 0;
        for (bi = 0; bi < CLASSES; bi = bi + 1)     b2_rom[bi] = 0;
        if (USE_BIAS != 0) begin
            $readmemh(BIAS_FILE_B1, b1_rom);
            $readmemh(BIAS_FILE_B2, b2_rom);
        end
    end

    localparam SAT_MAX = (1 << (DATA_WIDTH-1)) - 1;

    // ---- state -------------------------------------------------------------
    localparam [2:0] S_IDLE = 3'd0, S_RUN = 3'd1, S_DRAIN = 3'd2, S_OUT = 3'd3;
    reg [2:0]  state;
    reg        phase;            // 0 = layer 1, 1 = layer 2
    reg [15:0] o_cnt, i_cnt;     // output neuron / input index
    reg [1:0]  drain_cnt;

    wire [15:0] n_in  = phase ? HIDDEN_SIZE[15:0] : IN_FEATURES[15:0];
    wire [15:0] n_out = phase ? CLASSES[15:0]     : HIDDEN_SIZE[15:0];

    reg [(HIDDEN_SIZE*DATA_WIDTH)-1:0] hidden_reg;
    reg [(CLASSES*ACC_WIDTH)-1:0]      logits_reg;
    assign logits_out = logits_reg;
    assign argmax_class = ($signed(logits_reg[ACC_WIDTH +: ACC_WIDTH]) >
                           $signed(logits_reg[0 +: ACC_WIDTH])) ? 1'b1 : 1'b0;

    // ---- stage A: issue ROM read + operand fetch ---------------------------
    wire [15:0] addr1 = i_cnt * HIDDEN_SIZE + o_cnt;
    wire [15:0] addr2 = i_cnt * CLASSES + o_cnt;

    reg signed [DATA_WIDTH-1:0] w1_q, w2_q, x_q;
    reg        v_q, first_q, last_q, ph_q;
    reg [15:0] o_q;

    reg signed [ACC_WIDTH-1:0] bias_q;
    always @(posedge clk) begin
        w1_q <= w1_rom[addr1[11:0]];   // 2560 < 4096
        w2_q <= w2_rom[addr2[7:0]];    // 128 < 256
        // bias of the neuron being started (only used when first_q)
        bias_q <= (USE_BIAS == 0) ? {ACC_WIDTH{1'b0}}
                                  : (phase ? b2_rom[o_cnt[0 +: 1]] : b1_rom[o_cnt[5:0]]);
    end

    // ---- stage B: multiply-accumulate -------------------------------------
    reg signed [ACC_WIDTH-1:0] acc;
    wire signed [DATA_WIDTH-1:0] w_sel = ph_q ? w2_q : w1_q;
    wire signed [ACC_WIDTH-1:0]  prod  = w_sel * x_q;
    wire signed [ACC_WIDTH-1:0]  sum   = (first_q ? bias_q : acc) + prod;

    wire signed [ACC_WIDTH-1:0] sum_sh = sum >>> SHIFT1;

    always @(posedge clk) begin
        if (!rst_n) begin
            state      <= S_IDLE;
            phase      <= 1'b0;
            o_cnt      <= 16'd0;
            i_cnt      <= 16'd0;
            drain_cnt  <= 2'd0;
            v_q        <= 1'b0;
            first_q    <= 1'b0;
            last_q     <= 1'b0;
            ph_q       <= 1'b0;
            o_q        <= 16'd0;
            x_q        <= {DATA_WIDTH{1'b0}};
            acc        <= {ACC_WIDTH{1'b0}};
            hidden_reg <= {(HIDDEN_SIZE*DATA_WIDTH){1'b0}};
            logits_reg <= {(CLASSES*ACC_WIDTH){1'b0}};
            valid_out  <= 1'b0;
        end else begin
            valid_out <= 1'b0;
            v_q       <= 1'b0;

            // stage B (consumes registers loaded last cycle)
            if (v_q) begin
                acc <= sum;
                if (last_q) begin
                    if (!ph_q) begin
                        if (sum_sh <= 0)
                            hidden_reg[o_q*DATA_WIDTH +: DATA_WIDTH] <= {DATA_WIDTH{1'b0}};
                        else if (sum_sh > SAT_MAX)
                            hidden_reg[o_q*DATA_WIDTH +: DATA_WIDTH] <= SAT_MAX[DATA_WIDTH-1:0];
                        else
                            hidden_reg[o_q*DATA_WIDTH +: DATA_WIDTH] <= sum_sh[DATA_WIDTH-1:0];
                    end else begin
                        logits_reg[o_q*ACC_WIDTH +: ACC_WIDTH] <= sum;
                    end
                end
            end

            case (state)
                S_IDLE: begin
                    if (start) begin
                        state <= S_RUN;
                        phase <= 1'b0;
                        o_cnt <= 16'd0;
                        i_cnt <= 16'd0;
                    end
                end

                S_RUN: begin
                    // stage A: register operands for this (o_cnt, i_cnt)
                    x_q     <= phase ? $signed(hidden_reg[i_cnt*DATA_WIDTH +: DATA_WIDTH])
                                     : $signed(x_in[i_cnt*DATA_WIDTH +: DATA_WIDTH]);
                    v_q     <= 1'b1;
                    first_q <= (i_cnt == 16'd0);
                    last_q  <= (i_cnt == n_in - 1);
                    ph_q    <= phase;
                    o_q     <= o_cnt;
                    if (i_cnt == n_in - 1) begin
                        i_cnt <= 16'd0;
                        if (o_cnt == n_out - 1) begin
                            o_cnt     <= 16'd0;
                            drain_cnt <= 2'd0;
                            state     <= S_DRAIN;
                        end else begin
                            o_cnt <= o_cnt + 16'd1;
                        end
                    end else begin
                        i_cnt <= i_cnt + 16'd1;
                    end
                end

                // Let the 2-stage pipeline flush so the last result is stored.
                S_DRAIN: begin
                    drain_cnt <= drain_cnt + 2'd1;
                    if (drain_cnt == 2'd2) begin
                        if (!phase) begin
                            phase <= 1'b1;
                            state <= S_RUN;
                        end else begin
                            state <= S_OUT;
                        end
                    end
                end

                S_OUT: begin
                    valid_out <= 1'b1;
                    state     <= S_IDLE;
                end

                default: state <= S_IDLE;
            endcase
        end
    end

endmodule

`default_nettype wire
