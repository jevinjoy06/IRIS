// blackboard_top in DEMO mode (sw[7]=0): sw[0]=1 -> keyword vector -> one 'W' (0x57) on the UART, led[0]
// latched and the 7-seg wake counter digit 0 reads 1; sw[0]=0 -> silence. btn[0] clears the latch.
// The 7-seg scan is active low with exactly one anode on.
`timescale 1ns/1ps
`default_nettype none
module tb_blackboard_demo;
    reg clk = 0;
    reg [3:0] btn = 4'b0001;
    reg [7:0] sw = 8'h00;
    always #5 clk = ~clk;
    wire bclk, ws, uart_tx;
    wire [9:0] led;
    wire [3:0] seg_an;
    wire [7:0] seg_cat;
    blackboard_top #(
        .WEIGHT_FILE_W1("rtl/weights/w1.mem"), .WEIGHT_FILE_W2("rtl/weights/w2.mem"),
        .BIAS_FILE_B1("rtl/weights/b1.mem"), .BIAS_FILE_B2("rtl/weights/b2.mem"),
        .DEMO_POS_FILE("rtl/weights/demo_feat_pos.mem"), .DEMO_NEG_FILE("rtl/weights/demo_feat_neg.mem"),
        .SIN_FILE("rtl/weights/sin_rom.mem"), .HANN_FILE("rtl/weights/hann_rom.mem")) dut (
        .clk(clk), .btn(btn), .sw(sw), .i2s_sd(1'b0), .i2s_bclk(bclk), .i2s_ws(ws),
        .uart_tx(uart_tx), .led(led), .seg_an(seg_an), .seg_cat(seg_cat));

    integer nbytes = 0, bad = 0, b, errors = 0, an_bad = 0, one_seen = 0;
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
    // digit 0 showing "1": segments b,c lit -> cathode byte {dp,g,f,e,d,c,b,a} = 8'hF9 (active low)
    always @(posedge clk) begin
        if (seg_an !== 4'b1110 && seg_an !== 4'b1101 && seg_an !== 4'b1011 && seg_an !== 4'b0111) an_bad = an_bad + 1;
        if (seg_an == 4'b1110 && seg_cat == 8'hF9) one_seen = 1;
    end
    initial begin
        #100 btn = 4'b0000;
        #35000000;
        if (nbytes != 0 || led[0]) begin errors = errors + 1; $display("ERROR wake on non-keyword vector"); end
        sw = 8'h01;
        #35000000;
        if (nbytes != 1) begin errors = errors + 1; $display("ERROR keyword vector gave %0d bytes, expected 1", nbytes); end
        if (!led[0]) begin errors = errors + 1; $display("ERROR led[0] not latched"); end
        if (bad != 0) begin errors = errors + 1; $display("ERROR bad UART frames"); end
        if (an_bad != 0) begin errors = errors + 1; $display("ERROR seg_an not one-hot active low"); end
        if (!one_seen) begin errors = errors + 1; $display("ERROR 7-seg digit 0 never showed 1"); end
        sw = 8'h00;
        btn = 4'b0001; #200; btn = 4'b0000; #200;
        if (led[0]) begin errors = errors + 1; $display("ERROR btn[0] did not clear the wake latch"); end
        if (errors == 0) $display("PASS tb_blackboard_demo: %0d 'W' byte(s) for keyword vector, counter on 7-seg", nbytes);
        else $display("FAIL tb_blackboard_demo: %0d errors", errors);
        $finish;
    end
endmodule
`default_nettype wire
