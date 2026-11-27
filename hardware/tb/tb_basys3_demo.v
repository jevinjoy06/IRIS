// basys3_top in DEMO mode (sw[15]=0): canned held-out feature vectors go through the
// trained network. sw[0]=1 -> keyword vector -> 'W' on the UART + LD0; sw[0]=0 ->
// non-keyword vector -> silence. The wake gate (2 consecutive windows, 16-window
// refractory) turns the repeated keyword vector into exactly one 'W' per ~190 ms.
`timescale 1ns/1ps
`default_nettype none
module tb_basys3_demo;
    reg clk = 0, rst_btn = 1;
    reg [15:0] sw = 16'h0000;
    always #5 clk = ~clk;
    wire bclk, ws, uart_tx, led_wake, led_fe, led_ovr, led_mic;
    wire [7:0] led_level;
    basys3_top #(
        .WEIGHT_FILE_W1("rtl/weights/w1.mem"), .WEIGHT_FILE_W2("rtl/weights/w2.mem"),
        .BIAS_FILE_B1("rtl/weights/b1.mem"), .BIAS_FILE_B2("rtl/weights/b2.mem"),
        .DEMO_POS_FILE("rtl/weights/demo_feat_pos.mem"), .DEMO_NEG_FILE("rtl/weights/demo_feat_neg.mem"),
        .SIN_FILE("rtl/weights/sin_rom.mem"), .HANN_FILE("rtl/weights/hann_rom.mem")) dut (
        .clk(clk), .rst_btn(rst_btn), .sw(sw), .i2s_sd(1'b0), .i2s_bclk(bclk),
        .i2s_ws(ws), .uart_tx(uart_tx), .led_wake(led_wake), .led_fe(led_fe),
        .led_ovr(led_ovr), .led_mic(led_mic), .led_level(led_level));

    integer nbytes = 0, bad = 0, b, errors = 0;
    reg [7:0] rxb;
    initial begin
        forever begin
            @(negedge uart_tx);
            #4340;
            if (uart_tx !== 1'b0) bad = bad + 1;
            for (b = 0; b < 8; b = b + 1) begin #8680; rxb[b] = uart_tx; end
            #8680;
            if (uart_tx !== 1'b1 || rxb !== 8'h57) bad = bad + 1;
            nbytes = nbytes + 1;
        end
    end
    initial begin
        #100 rst_btn = 0;
        // non-keyword vector for 3 auto-start periods (10.5 ms each)
        #35000000;
        if (nbytes != 0 || led_wake) begin errors = errors + 1; $display("ERROR wake on non-keyword vector"); end
        sw = 16'h0001;
        #35000000;
        if (nbytes != 1) begin errors = errors + 1; $display("ERROR keyword vector gave %0d bytes, expected exactly 1 (gate)", nbytes); end
        if (!led_wake) begin errors = errors + 1; $display("ERROR LD0 not latched"); end
        if (bad != 0) begin errors = errors + 1; $display("ERROR bad UART frames"); end
        if (errors == 0) $display("PASS tb_basys3_demo: %0d 'W' bytes for keyword vector, none for non-keyword", nbytes);
        else $display("FAIL tb_basys3_demo: %0d errors", errors);
        $finish;
    end
endmodule
`default_nettype wire
