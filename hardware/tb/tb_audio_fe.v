// End-to-end front-end test: behavioural SPH0645 (datasheet I2S timing) ->
// i2s_rx -> audio_fe, compared bit-exactly with hardware/ml/frontend.py.
//  - every i2s_rx sample must equal the 24-bit word the mic model sent
//  - the 2 feature vectors (after 40 and 48 frames) must match fe_exp.mem
// BCLK is run faster than the real 1.04 MHz (BCLK_HALF=4) so the sim is short;
// the DFT needs ~33k clk per 256-sample frame and the frame period here is 131k clk.
`timescale 1ns/1ps
`default_nettype none
module tb_audio_fe;
    localparam NS = 48*256;
    reg clk = 0, rst_n = 0;
    always #5 clk = ~clk;

    wire bclk, ws;
    reg  sd_r = 0;
    wire [23:0] sample;
    wire sample_valid;
    i2s_rx #(.BCLK_HALF(4), .MSB_DELAY(1)) rx (
        .clk(clk), .rst_n(rst_n), .bclk(bclk), .ws(ws), .sd(sd_r),
        .sample(sample), .sample_valid(sample_valid));

    wire [639:0] feat_bus; wire feat_valid, overrun;
    audio_fe fe (.clk(clk), .rst_n(rst_n), .sample16(sample[23:8]),
                 .sample_valid(sample_valid), .feat_bus(feat_bus),
                 .feat_valid(feat_valid), .overrun(overrun));

    // ---- behavioural microphone (SELECT = low -> drives DATA while WS = 0) ----
    reg [23:0] in_mem [0:NS-1];
    reg [15:0] exp_mem [0:79];
    integer widx, bitpos;
    reg ws_prev, slot_left;
    reg [23:0] word;
    initial begin
        $readmemh("tb/vectors/fe_in.mem", in_mem);
        $readmemh("tb/vectors/fe_exp.mem", exp_mem);
        widx = 0; bitpos = 0; ws_prev = 0; slot_left = 1; word = in_mem[0]; widx = 1;
    end
    always @(negedge bclk) begin
        #1;
        if (ws !== ws_prev) begin
            ws_prev = ws; bitpos = 0; slot_left = !ws;
            if (!ws) begin word = (widx < NS) ? in_mem[widx] : 24'd0; widx = widx + 1; end
        end
    end
    always @(posedge bclk) begin
        #10;   // data delay after the rising edge (datasheet tsr)
        if (slot_left && bitpos < 24) sd_r = word[23 - bitpos];
        else sd_r = 1'b0;                      // zeros / tri-state with pull-down
        bitpos = bitpos + 1;
    end

    // ---- checks ----
    integer errors = 0, nsamp = 0, nvec = 0, i;
    always @(posedge clk) if (sample_valid && nsamp < NS) begin
        if (sample !== in_mem[nsamp]) begin
            errors = errors + 1;
            if (errors < 10) $display("ERROR i2s sample %0d: got %h exp %h", nsamp, sample, in_mem[nsamp]);
        end
        nsamp = nsamp + 1;
    end
    always @(posedge clk) if (feat_valid) begin
        for (i = 0; i < 40; i = i + 1)
            if (feat_bus[i*16 +: 16] !== exp_mem[nvec*40 + i]) begin
                errors = errors + 1;
                if (errors < 20) $display("MISMATCH vec %0d feat %0d: got %0d exp %0d", nvec, i,
                    $signed(feat_bus[i*16 +: 16]), $signed(exp_mem[nvec*40+i]));
            end
        $display("feature vector %0d checked at sample %0d", nvec, nsamp);
        nvec = nvec + 1;
    end

    initial begin
        #100 rst_n = 1;
        wait (nvec == 2);
        #1000;
        if (overrun) begin errors = errors + 1; $display("ERROR overrun flagged"); end
        if (nsamp < NS - 2) begin errors = errors + 1; $display("ERROR only %0d samples", nsamp); end
        if (errors == 0) $display("PASS tb_audio_fe: %0d samples, %0d feature vectors bit-exact", nsamp, nvec);
        else $display("FAIL tb_audio_fe: %0d errors", errors);
        $finish;
    end
    initial begin #4000000000; $display("FAIL timeout"); $finish; end
endmodule
`default_nettype wire
