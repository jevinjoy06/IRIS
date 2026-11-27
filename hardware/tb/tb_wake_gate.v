// wake_gate (N consecutive positive windows + refractory) vs the Python reference
// ml/wakegate.py: 6 (N, REFRACT) configurations run in parallel over the same 800
// decision windows (tb/vectors/gate_in.mem, from ml/gen_gate_vectors.py). Every
// window's fire output must match gate_exp_<k>.mem exactly. Valid pulses come with
// irregular gaps (2..5 clocks) to check that the gate only advances on `valid`.
`timescale 1ns/1ps
`default_nettype none
module tb_wake_gate;
    `include "tb/vectors/gate_params.vh"
    reg clk = 0, rst_n = 0;
    always #5 clk = ~clk;
    reg valid = 0, pos = 0;
    wire [5:0] fire;

    wake_gate #(.N_CONSEC(GATE_N0), .REFRACT(GATE_R0)) g0 (.clk(clk), .rst_n(rst_n), .valid(valid), .pos(pos), .fire(fire[0]));
    wake_gate #(.N_CONSEC(GATE_N1), .REFRACT(GATE_R1)) g1 (.clk(clk), .rst_n(rst_n), .valid(valid), .pos(pos), .fire(fire[1]));
    wake_gate #(.N_CONSEC(GATE_N2), .REFRACT(GATE_R2)) g2 (.clk(clk), .rst_n(rst_n), .valid(valid), .pos(pos), .fire(fire[2]));
    wake_gate #(.N_CONSEC(GATE_N3), .REFRACT(GATE_R3)) g3 (.clk(clk), .rst_n(rst_n), .valid(valid), .pos(pos), .fire(fire[3]));
    wake_gate #(.N_CONSEC(GATE_N4), .REFRACT(GATE_R4)) g4 (.clk(clk), .rst_n(rst_n), .valid(valid), .pos(pos), .fire(fire[4]));
    wake_gate #(.N_CONSEC(GATE_N5), .REFRACT(GATE_R5)) g5 (.clk(clk), .rst_n(rst_n), .valid(valid), .pos(pos), .fire(fire[5]));

    reg inp [0:GATE_WINDOWS-1];
    reg e0 [0:GATE_WINDOWS-1];
    reg e1 [0:GATE_WINDOWS-1];
    reg e2 [0:GATE_WINDOWS-1];
    reg e3 [0:GATE_WINDOWS-1];
    reg e4 [0:GATE_WINDOWS-1];
    reg e5 [0:GATE_WINDOWS-1];
    initial begin
        $readmemh("tb/vectors/gate_in.mem", inp);
        $readmemh("tb/vectors/gate_exp_0.mem", e0);
        $readmemh("tb/vectors/gate_exp_1.mem", e1);
        $readmemh("tb/vectors/gate_exp_2.mem", e2);
        $readmemh("tb/vectors/gate_exp_3.mem", e3);
        $readmemh("tb/vectors/gate_exp_4.mem", e4);
        $readmemh("tb/vectors/gate_exp_5.mem", e5);
    end

    integer i, gap, errors = 0, events = 0, extra_fire = 0;
    reg [5:0] exp_v;
    // `pos` toggles randomly between valid pulses: only the value at `valid` may matter.
    always @(posedge clk) if (!valid) pos <= $random;

    initial begin
        repeat (4) @(posedge clk);
        rst_n = 1;
        for (i = 0; i < GATE_WINDOWS; i = i + 1) begin
            gap = 2 + (i % 4);
            repeat (gap) @(posedge clk);
            #1 valid = 1; pos = inp[i];
            @(posedge clk); #1 valid = 0;
            // fire is registered: visible right after the clock edge that sampled valid
            exp_v = {e5[i], e4[i], e3[i], e2[i], e1[i], e0[i]};
            if (fire !== exp_v) begin
                errors = errors + 1;
                if (errors < 10) $display("ERROR window %0d: fire=%b expected=%b", i, fire, exp_v);
            end
            events = events + fire[4];
            // must be a one-clock pulse
            @(posedge clk); #1;
            if (fire !== 6'b0) begin extra_fire = extra_fire + 1; errors = errors + 1; $display("ERROR window %0d: fire not a 1-clk pulse", i); end
        end
        if (errors == 0) $display("PASS tb_wake_gate: %0d windows x 6 configs bit-exact vs Python (config4: %0d events)", GATE_WINDOWS, events);
        else $display("FAIL tb_wake_gate: %0d errors", errors);
        $finish;
    end
    initial begin #50000000; $display("FAIL timeout"); $finish; end
endmodule
`default_nettype wire
