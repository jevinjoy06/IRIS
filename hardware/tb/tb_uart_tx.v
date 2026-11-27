// Testbench for uart_tx module — 8N1 UART transmitter
//
// Test cases:
//   1. Send 0x55 (01010101 binary) — verify bit pattern
//   2. Send 0xAA (10101010 binary) — verify bit pattern
//   3. Verify busy goes high and returns to low after 10 bit periods
//   4. Verify tx stays idle (high) when no send
//   5. Verify send is ignored while busy
//
// Clock: 100 MHz (10 ns period)
// Baud: 115200 → bit period = 8.68 µs ≈ 868 cycles
//

`timescale 1ns / 1ps

module tb_uart_tx;

    reg         clk;
    reg         rst_n;
    reg  [7:0]  data_in;
    reg         send;
    wire        tx;
    wire        busy;

    // Instantiate uart_tx
    uart_tx #(
        .CLK_FREQ(100_000_000),
        .BAUD_RATE(115_200)
    ) dut (
        .clk(clk),
        .rst_n(rst_n),
        .data_in(data_in),
        .send(send),
        .tx(tx),
        .busy(busy)
    );

    // Clock generation: 10 ns period (100 MHz)
    initial begin
        clk = 1'b0;
        forever #5 clk = ~clk;
    end


    // ------------------------------------------------------------------
    // Frame checker: independent receiver that samples mid-bit at 115200
    // baud (8680 ns/bit) and compares each frame to the expected sequence.
    // Expected frames: 0x55, 0xAA, 0xFF, 0x12 (the 0x34 send is ignored).
    // ------------------------------------------------------------------
    localparam BIT_NS = 8680;
    reg [7:0] expected [0:3];
    reg [7:0] rx_byte;
    integer   frame_idx;
    integer   rx_i;
    integer   frame_errors;
    real      t_start;
    initial begin
        expected[0] = 8'h55; expected[1] = 8'hAA;
        expected[2] = 8'hFF; expected[3] = 8'h12;
        frame_idx = 0; frame_errors = 0;
    end
    // Baud accuracy: busy is high for exactly 10 bit times (868 clk x 10 = 86800 ns).
    // The frame checker below samples on its own 8680 ns grid, so this measures the
    // DUT's real divisor.
    real t_busy_rise;
    always @(posedge busy) t_busy_rise = $realtime;
    always @(negedge busy) if (rst_n === 1'b1) begin
        if (($realtime - t_busy_rise) < 10*BIT_NS - 100.0 || ($realtime - t_busy_rise) > 10*BIT_NS + 100.0) begin
            $display("FAIL: busy lasted %0.0f ns, expected %0d ns (baud divisor wrong)",
                     $realtime - t_busy_rise, 10*BIT_NS);
            frame_errors = frame_errors + 1;
        end else
            $display("PASS: frame length %0.0f ns", $realtime - t_busy_rise);
    end

    always @(negedge tx) begin
        if (rst_n === 1'b1) begin
            t_start = $realtime;
            #(BIT_NS/2);
            if (tx !== 1'b0) begin
                $display("FAIL: start bit not low at mid-bit"); frame_errors = frame_errors + 1;
            end
            for (rx_i = 0; rx_i < 8; rx_i = rx_i + 1) begin
                #(BIT_NS);
                rx_byte[rx_i] = tx;
            end
            #(BIT_NS);
            if (tx !== 1'b1) begin
                $display("FAIL: stop bit not high"); frame_errors = frame_errors + 1;
            end
            if (frame_idx > 3 || rx_byte !== expected[frame_idx]) begin
                $display("FAIL: frame %0d got 0x%02h expected 0x%02h", frame_idx, rx_byte,
                         (frame_idx > 3) ? 8'hxx : expected[frame_idx]);
                frame_errors = frame_errors + 1;
            end else begin
                $display("PASS: frame %0d = 0x%02h (8N1 @115200)", frame_idx, rx_byte);
            end
            frame_idx = frame_idx + 1;
        end
    end

    // Test stimulus
    initial begin
        $dumpfile("sim/out/tb_uart_tx.vcd");
        $dumpvars(0, tb_uart_tx);

        // Initialize
        rst_n = 1'b0;
        send = 1'b0;
        data_in = 8'd0;

        // Reset pulse
        #20;
        rst_n = 1'b1;
        #20;

        // ================================================================
        // Test 1: Send 0x55 (01010101 binary)
        // ================================================================
        $display("Test 1: Send 0x55 (01010101 binary)");
        data_in = 8'h55;
        send = 1'b1;
        #10;
        send = 1'b0;

        // Wait for transmission to complete (~10 * 868 * 10 = 86.8 µs)
        wait (!busy);
        #100;

        // ================================================================
        // Test 2: Send 0xAA (10101010 binary)
        // ================================================================
        $display("Test 2: Send 0xAA (10101010 binary)");
        data_in = 8'hAA;
        send = 1'b1;
        #10;
        send = 1'b0;

        wait (!busy);
        #100;

        // ================================================================
        // Test 3: Verify busy goes high then low
        // ================================================================
        $display("Test 3: Verify busy pulse");
        data_in = 8'hFF;
        send = 1'b1;
        #10;
        send = 1'b0;
        // After one clock cycle, busy should be high
        #10;
        if (busy !== 1'b1) begin
            $display("FAIL: busy should be high after send");
        end else begin
            $display("PASS: busy went high");
        end

        wait (!busy);
        $display("PASS: busy returned to low");
        #100;

        // ================================================================
        // Test 4: Verify tx stays idle when no send
        // ================================================================
        $display("Test 4: Verify tx idles high when no activity");
        #1000;
        if (tx !== 1'b1) begin
            $display("FAIL: tx should be idle (high) with no send");
        end else begin
            $display("PASS: tx remains idle");
        end

        // ================================================================
        // Test 5: Verify send is ignored while busy
        // ================================================================
        $display("Test 5: Verify send ignored while busy");
        data_in = 8'h12;
        send = 1'b1;
        #10;
        send = 1'b0;

        // Try to send another byte while still transmitting
        #8680;  // ~1 bit period
        data_in = 8'h34;
        send = 1'b1;
        $display("Attempted send while busy; should be ignored");
        #10;
        send = 1'b0;

        wait (!busy);
        $display("PASS: First transmission completed (second send was ignored)");
        #100;

        // ================================================================
        // Summary
        // ================================================================
        #(BIT_NS);   // let the checker finish the last frame
        if (frame_idx !== 4) begin
            $display("FAIL: expected 4 frames, saw %0d", frame_idx);
            frame_errors = frame_errors + 1;
        end
        if (frame_errors == 0) $display("\n=== tb_uart_tx: PASS ===");
        else                   $display("\n=== tb_uart_tx: FAIL (%0d frame errors) ===", frame_errors);
        $finish;
    end

    // Optional: monitor tx line for debugging
    initial begin
        forever begin
            @(tx);
            if (tx === 1'bx) begin
                $display("WARNING: tx is unknown at time %t", $time);
            end
        end
    end

endmodule
