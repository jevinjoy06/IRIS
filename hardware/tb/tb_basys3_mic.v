// Whole-board test of basys3_top in MIC mode (sw[15]=1): a real held-out keyword clip
// (tb/vectors/sys_in.mem) is played by a behavioural SPH0645 over I2S through
// i2s_rx -> audio_fe -> nn_seq (trained weights) -> UART. Expected number of 'W'
// bytes comes from the Python fixed-point model + wake gate (ml/gen_system_vectors.py).
// BCLK_HALF=4 speeds the mic up ~12x (the front-end needs 33k clk per frame).
`timescale 1ns/1ps
`default_nettype none
module tb_basys3_mic;
    localparam NS = 56*256;
    reg clk = 0, rst_btn = 1;
    always #5 clk = ~clk;
    wire bclk, ws, uart_tx, led_wake, led_fe, led_ovr, led_mic;
    wire [7:0] led_level;
    reg sd_r = 0;
    basys3_top #(.BCLK_HALF(4),
        .WEIGHT_FILE_W1("rtl/weights/w1.mem"), .WEIGHT_FILE_W2("rtl/weights/w2.mem"),
        .BIAS_FILE_B1("rtl/weights/b1.mem"), .BIAS_FILE_B2("rtl/weights/b2.mem"),
        .DEMO_POS_FILE("rtl/weights/demo_feat_pos.mem"), .DEMO_NEG_FILE("rtl/weights/demo_feat_neg.mem"),
        .SIN_FILE("rtl/weights/sin_rom.mem"), .HANN_FILE("rtl/weights/hann_rom.mem")) dut (
        .clk(clk), .rst_btn(rst_btn), .sw(16'h8000), .i2s_sd(sd_r), .i2s_bclk(bclk),
        .i2s_ws(ws), .uart_tx(uart_tx), .led_wake(led_wake), .led_fe(led_fe),
        .led_ovr(led_ovr), .led_mic(led_mic), .led_level(led_level));

    reg [23:0] in_mem [0:NS-1];
    reg [31:0] exp_txt;
    integer widx, bitpos, fd, r;
    reg ws_prev, slot_left;
    reg [23:0] word;
    integer expected;
    initial begin
        $readmemh("tb/vectors/sys_in.mem", in_mem);
        fd = $fopen("tb/vectors/sys_wakes.txt", "r");
        r = $fscanf(fd, "%d", expected);
        $fclose(fd);
        widx = 1; bitpos = 0; ws_prev = 0; slot_left = 1; word = in_mem[0];
    end
    always @(negedge bclk) begin
        #1;
        if (ws !== ws_prev) begin
            ws_prev = ws; bitpos = 0; slot_left = !ws;
            if (!ws) begin word = (widx < NS) ? in_mem[widx] : 24'd0; widx = widx + 1; end
        end
    end
    always @(posedge bclk) begin
        #10;
        sd_r = (slot_left && bitpos < 24) ? word[23 - bitpos] : 1'b0;
        bitpos = bitpos + 1;
    end

    // UART receiver, 115200 8N1
    integer nbytes = 0, bad = 0, b;
    reg [7:0] rxb;
    initial begin
        forever begin
            @(negedge uart_tx);
            #4340;                       // middle of start bit
            if (uart_tx !== 1'b0) bad = bad + 1;
            for (b = 0; b < 8; b = b + 1) begin #8680; rxb[b] = uart_tx; end
            #8680;
            if (uart_tx !== 1'b1) bad = bad + 1;
            if (rxb !== 8'h57) bad = bad + 1;
            nbytes = nbytes + 1;
        end
    end

    integer errors = 0;
    initial begin
        #100 rst_btn = 0;
        wait (widx >= NS + 2);           // whole clip streamed
        #4000000;                         // let the last DFT + inference + UART finish (4 ms)
        if (nbytes !== expected) begin errors = errors + 1; $display("ERROR got %0d 'W' bytes, expected %0d", nbytes, expected); end
        if (bad != 0) begin errors = errors + 1; $display("ERROR %0d bad UART frames", bad); end
        if (!led_wake) begin errors = errors + 1; $display("ERROR wake LED not latched"); end
        if (led_ovr) begin errors = errors + 1; $display("ERROR front-end overrun"); end
        if (errors == 0) $display("PASS tb_basys3_mic: %0d 'W' bytes as predicted by the fixed-point model", nbytes);
        else $display("FAIL tb_basys3_mic: %0d errors", errors);
        $finish;
    end
    initial begin #2000000000; $display("FAIL timeout"); $finish; end
endmodule
`default_nettype wire
