// nn_seq with the TRAINED weights (rtl/weights/w1,w2,b1,b2.mem) and the layer-1
// shift: logits must equal the Python fixed-point reference (ml/nnref.py) bit for
// bit on 37 real held-out feature vectors (keyword, non-keyword, false accepts,
// misses, plus +/-500 saturation extremes).
`timescale 1ns/1ps
`default_nettype none
module tb_nn_seq_trained;
    `include "tb/vectors/nn_params.vh"
    reg clk = 0, rst_n = 0, start = 0;
    always #5 clk = ~clk;
    reg  [639:0] x_in;
    wire [63:0]  logits;
    wire         argmax, valid;
    nn_seq #(.USE_BIAS(1), .SHIFT1(NN_SHIFT1)) dut (
        .clk(clk), .rst_n(rst_n), .start(start), .x_in(x_in),
        .logits_out(logits), .argmax_class(argmax), .valid_out(valid));

    reg [15:0] xv  [0:NN_VECS*40-1];
    reg [31:0] exv [0:NN_VECS*2-1];
    integer v, i, errors = 0, wakes = 0;
    initial begin
        $readmemh("tb/vectors/nn_x.mem", xv);
        $readmemh("tb/vectors/nn_exp.mem", exv);
        #50 rst_n = 1;
        for (v = 0; v < NN_VECS; v = v + 1) begin
            for (i = 0; i < 40; i = i + 1) x_in[i*16 +: 16] = xv[v*40 + i];
            @(posedge clk); start <= 1; @(posedge clk); start <= 0;
            wait (valid); @(posedge clk);
            if (logits[31:0] !== exv[v*2] || logits[63:32] !== exv[v*2+1]) begin
                errors = errors + 1;
                $display("MISMATCH vec %0d: got %0d,%0d exp %0d,%0d", v, $signed(logits[31:0]),
                    $signed(logits[63:32]), $signed(exv[v*2]), $signed(exv[v*2+1]));
            end
            if (argmax != ($signed(exv[v*2+1]) > $signed(exv[v*2]))) begin
                errors = errors + 1; $display("MISMATCH argmax vec %0d", v);
            end
            wakes = wakes + argmax;
        end
        if (errors == 0) $display("PASS tb_nn_seq_trained: %0d vectors bit-exact (%0d wake)", NN_VECS, wakes);
        else $display("FAIL tb_nn_seq_trained: %0d errors", errors);
        $finish;
    end
    initial begin #50000000; $display("FAIL timeout"); $finish; end
endmodule
`default_nettype wire
