// Audio front-end: 16-bit PCM samples -> 40 INT16 features for nn_seq.
// Bit-exact with hardware/ml/frontend.py (see that file for the definition).
//
//   sample16 -> Hann window (Q15) -> 256-sample frames (no overlap) ->
//   direct DFT of bins 2..127 on 2 multipliers (cos/sin from one 256-entry ROM)
//   -> power (re>>>16)^2+(im>>>16)^2 -> 8 band sums -> log2*16 (priority encoder +
//   4-bit mantissa) -> sum of 8 frames per slot >>3 -> 5-slot window (640 ms)
//   -> mean removal -> feat_bus[40*16], feat_valid pulse every 8 frames.
//
// Timing: one frame = 256 samples; the DFT of a frame takes ~126*262 = 33k clk,
// so the sample period must be >= ~130 clk (real design: 6144 clk at 16.3 kHz).
// If a frame completes while the previous one is still being processed,
// `overrun` latches (frame dropped).
`default_nettype none

module audio_fe #(
    parameter SIN_FILE  = "rtl/weights/sin_rom.mem",
    parameter HANN_FILE = "rtl/weights/hann_rom.mem"
)(
    input  wire         clk,
    input  wire         rst_n,
    input  wire [15:0]  sample16,
    input  wire         sample_valid,
    output reg  [639:0] feat_bus,
    output reg          feat_valid,
    output reg          overrun
);
    // ---------------- ROMs ----------------
    reg signed [15:0] sin_rom  [0:255];
    reg signed [15:0] hann_rom [0:255];
    initial begin
        $readmemh(SIN_FILE, sin_rom);
        $readmemh(HANN_FILE, hann_rom);
    end

    localparam [3:0] S_IDLE = 4'd0, S_RUN = 4'd1, S_SQ1 = 4'd2, S_SQ2 = 4'd3,
                     S_ACC  = 4'd4, S_LG1 = 4'd5, S_LG2 = 4'd6, S_NEXT = 4'd7,
                     S_SUM  = 4'd8, S_ADD = 4'd9, S_MEAN = 4'd10, S_WR = 4'd11;
    reg [3:0] st;
    wire dft_busy = (st != S_IDLE);

    // ---------------- capture + window ----------------
    (* ram_style = "block" *) reg signed [15:0] fbuf [0:511];
    reg [7:0] wr_n;
    reg       wr_half;
    reg signed [15:0] hann_q;
    always @(posedge clk) hann_q <= hann_rom[wr_n];
    wire signed [31:0] wprod = $signed(sample16) * hann_q;
    wire signed [31:0] wsh   = wprod >>> 15;
    wire signed [15:0] xw    = wsh[15:0];

    reg        frame_half;
    reg        dft_start;       // 1-clk pulse from capture to the DFT FSM

    always @(posedge clk) begin
        dft_start <= 1'b0;
        if (!rst_n) begin
            wr_n <= 8'd0; wr_half <= 1'b0; overrun <= 1'b0; frame_half <= 1'b0;
        end else if (sample_valid) begin
            fbuf[{wr_half, wr_n}] <= xw;
            wr_n <= wr_n + 8'd1;
            if (wr_n == 8'd255) begin
                wr_half    <= ~wr_half;
                dft_start  <= 1'b1;
                frame_half <= wr_half;
                if (dft_busy) overrun <= 1'b1;
            end
        end
    end

    // ---------------- DFT engine ----------------
    reg [8:0]  cnt;
    reg [7:0]  k;            // current DFT bin
    reg [7:0]  m;            // (k*n) & 255
    reg [7:0]  n_rd;
    reg        half_rd;
    reg signed [15:0] xbuf_q, c_q, s_q;
    reg signed [31:0] pr, pi_;
    reg signed [47:0] acc_re, acc_im;
    reg               v1, v2;
    reg signed [23:0] re_s, im_s;
    reg [47:0]        sq_re, sq_im;
    reg [51:0]        E;
    reg [5:0]         pidx;
    reg [9:0]         lval;
    reg [12:0]        slot_sum [0:7];
    reg [2:0]         frame_cnt;
    reg [2:0]         slots;
    reg [399:0]       ring;
    reg [79:0]        newslot;
    reg [5:0]         idx;
    reg [15:0]        vsum;
    reg [15:0]        meanv;

    // {is_last_bin_of_band, band[2:0]} for bin kk (edges 2,4,7,11,17,27,42,67,128)
    function [3:0] band_of;
        input [7:0] kk;
        begin
            if      (kk < 4)   band_of = {(kk == 8'd3),   3'd0};
            else if (kk < 7)   band_of = {(kk == 8'd6),   3'd1};
            else if (kk < 11)  band_of = {(kk == 8'd10),  3'd2};
            else if (kk < 17)  band_of = {(kk == 8'd16),  3'd3};
            else if (kk < 27)  band_of = {(kk == 8'd26),  3'd4};
            else if (kk < 42)  band_of = {(kk == 8'd41),  3'd5};
            else if (kk < 67)  band_of = {(kk == 8'd66),  3'd6};
            else               band_of = {(kk == 8'd127), 3'd7};
        end
    endfunction
    wire [3:0] bk = band_of(k);

    // priority encoder: index of the most significant 1 of E
    reg [5:0] pe;
    integer   pi_i;
    always @* begin
        pe = 6'd0;
        for (pi_i = 0; pi_i < 52; pi_i = pi_i + 1)
            if (E[pi_i]) pe = pi_i[5:0];
    end
    wire [51:0] E_up   = E << (6'd51 - pidx);    // msb at bit 51
    wire [3:0]  frac_w = E_up[50:47];            // 4 bits under the msb

    wire [7:0] m_cos = m + 8'd64;
    always @(posedge clk) begin
        xbuf_q <= fbuf[{half_rd, n_rd}];
        s_q    <= sin_rom[m];
        c_q    <= sin_rom[m_cos];
    end

    wire [31:0] mprod = {16'd0, vsum} * 32'd1638;
    wire [15:0] ring_i = {6'd0, ring[idx*10 +: 10]};
    integer bi;

    always @(posedge clk) begin
        feat_valid <= 1'b0;
        if (!rst_n) begin
            st <= S_IDLE; cnt <= 0; k <= 8'd2; m <= 0; n_rd <= 0;
            half_rd <= 0; v1 <= 0; v2 <= 0; acc_re <= 0; acc_im <= 0; E <= 0;
            frame_cnt <= 0; slots <= 0; ring <= 0; feat_bus <= 0;
            for (bi = 0; bi < 8; bi = bi + 1) slot_sum[bi] <= 13'd0;
            pidx <= 0; lval <= 0; idx <= 0; vsum <= 0; meanv <= 0; newslot <= 0;
            pr <= 0; pi_ <= 0; re_s <= 0; im_s <= 0; sq_re <= 0; sq_im <= 0;
        end else begin
            case (st)
                S_IDLE: begin
                    if (dft_start) begin
                        half_rd <= frame_half;
                        k <= 8'd2; cnt <= 0; m <= 0; n_rd <= 0;
                        acc_re <= 0; acc_im <= 0; v1 <= 0; v2 <= 0; E <= 0;
                        st <= S_RUN;
                    end
                end

                // cycle c issues address n=c; xbuf_q/s_q/c_q valid at c+1 (v1),
                // products registered valid at c+2 (v2), accumulator final after 257.
                S_RUN: begin
                    n_rd <= n_rd + 8'd1;
                    m    <= m + k;
                    cnt  <= cnt + 9'd1;
                    v1   <= (cnt < 9'd256);
                    v2   <= v1;
                    pr   <= xbuf_q * c_q;
                    pi_  <= xbuf_q * s_q;
                    if (v2) begin
                        acc_re <= acc_re + pr;
                        acc_im <= acc_im + pi_;
                    end
                    if (cnt == 9'd257) st <= S_SQ1;
                end

                S_SQ1: begin
                    re_s <= acc_re >>> 16;
                    im_s <= acc_im >>> 16;
                    st <= S_SQ2;
                end
                S_SQ2: begin
                    sq_re <= re_s * re_s;
                    sq_im <= im_s * im_s;
                    st <= S_ACC;
                end
                S_ACC: begin
                    E  <= E + sq_re + sq_im;
                    st <= bk[3] ? S_LG1 : S_NEXT;
                end
                S_LG1: begin
                    pidx <= pe;
                    st <= S_LG2;
                end
                S_LG2: begin
                    lval <= (E == 52'd0) ? 10'd0 : ({4'd0, pidx} << 4) + {6'd0, frac_w};
                    st <= S_NEXT;
                end
                S_NEXT: begin
                    if (bk[3]) begin
                        slot_sum[bk[2:0]] <= slot_sum[bk[2:0]] + lval;
                        E <= 52'd0;
                    end
                    if (k == 8'd127) begin
                        if (frame_cnt == 3'd7) begin
                            frame_cnt <= 3'd0;
                            idx <= 6'd0;
                            st  <= S_SUM;
                        end else begin
                            frame_cnt <= frame_cnt + 3'd1;
                            st <= S_IDLE;
                        end
                    end else begin
                        k <= k + 8'd1; cnt <= 0; m <= 0; n_rd <= 0;
                        acc_re <= 0; acc_im <= 0; v1 <= 0; v2 <= 0;
                        st <= S_RUN;
                    end
                end

                // slot complete: shift in the new slot, sum the 40 values, then
                // write mean-removed features.
                S_SUM: begin
                    if (idx == 6'd0) begin
                        for (bi = 0; bi < 8; bi = bi + 1) begin
                            newslot[bi*10 +: 10] <= slot_sum[bi][12:3];
                            slot_sum[bi] <= 13'd0;
                        end
                        idx <= 6'd1;
                    end else begin
                        ring <= {newslot, ring[399:80]};
                        if (slots != 3'd5) slots <= slots + 3'd1;
                        idx <= 6'd0; vsum <= 16'd0;
                        st <= S_ADD;
                    end
                end
                S_ADD: begin
                    vsum <= vsum + ring_i;
                    if (idx == 6'd39) begin idx <= 6'd0; st <= S_MEAN; end
                    else idx <= idx + 6'd1;
                end
                S_MEAN: begin
                    meanv <= mprod[31:16];
                    idx <= 6'd0;
                    st <= S_WR;
                end
                S_WR: begin
                    feat_bus[idx*16 +: 16] <= ring_i - meanv;
                    if (idx == 6'd39) begin
                        if (slots == 3'd5) feat_valid <= 1'b1;
                        st <= S_IDLE;
                    end else idx <= idx + 6'd1;
                end
                default: st <= S_IDLE;
            endcase
        end
    end
endmodule
`default_nettype wire
