// iris_top with the default wake gate (2 consecutive positive inferences, 16-window
// refractory) -> UART. Uses the same synthetic weights as tb_iris_wake
// (logits = [0, x0]: x0 > 0 is a positive window, x0 = 0 a negative one).
//
//   1 positive              -> no 'W'
//   2nd consecutive positive -> exactly one 'W'
//   16 further positives     -> nothing (refractory), LED already latched
//   positive, negative, positive -> nothing (not consecutive)
//   positive, positive       -> second 'W' (total 2)
`timescale 1ns / 1ps

module tb_iris_gate;
    localparam BIT_NS = 8680;
    reg clk = 0, rst_btn = 1, start = 0;
    reg [639:0] act_in = 0;
    wire uart_tx, led_wake;

    iris_top #(
        .DATA_WIDTH(16), .IN_FEATURES(40), .HIDDEN_SIZE(64), .CLASSES(2), .ACC_WIDTH(32),
        .WEIGHT_FILE_W1("sim/out/wake_w1.mem"), .WEIGHT_FILE_W2("sim/out/wake_w2.mem")
    ) dut (.clk(clk), .rst_btn(rst_btn), .act_in(act_in), .start(start),
           .uart_tx(uart_tx), .led_wake(led_wake));
    always #5 clk = ~clk;

    integer frames = 0, errors = 0, i, bad = 0;
    reg [7:0] rx_byte;
    always @(negedge uart_tx) if (!rst_btn) begin
        #(BIT_NS/2);
        for (i = 0; i < 8; i = i + 1) begin #(BIT_NS); rx_byte[i] = uart_tx; end
        #(BIT_NS);
        if (rx_byte !== 8'h57 || uart_tx !== 1'b1) bad = bad + 1;
        frames = frames + 1;
    end

    task infer(input integer x0, input integer expect_frames, input [255:0] what);
        begin
            act_in[15:0] = x0;
            @(posedge clk); start <= 1'b1;
            @(posedge clk); start <= 1'b0;
            #200000;                       // inference (~27 us) + UART frame (~87 us) + margin
            if (frames !== expect_frames) begin
                errors = errors + 1;
                $display("ERROR %0s: frames=%0d expected %0d", what, frames, expect_frames);
            end
        end
    endtask

    integer k;
    initial begin
        #100 rst_btn = 0; #100;
        infer(100, 0, "1st positive");
        infer(100, 1, "2nd consecutive positive");
        for (k = 0; k < 16; k = k + 1) infer(100, 1, "refractory positive");
        infer(100, 1, "positive after refractory (count 1)");
        infer(0,   1, "negative resets");
        infer(100, 1, "isolated positive");
        infer(100, 2, "two consecutive again");
        if (led_wake !== 1'b1) begin errors = errors + 1; $display("ERROR led_wake not latched"); end
        if (bad != 0) begin errors = errors + 1; $display("ERROR %0d bad UART frames", bad); end
        if (errors == 0) $display("=== tb_iris_gate: PASS (gate N=2/R=16 through iris_top + UART) ===");
        else $display("=== tb_iris_gate: FAIL (%0d errors) ===", errors);
        $finish;
    end
endmodule
