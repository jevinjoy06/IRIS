// Wake decision stage: N consecutive positive windows + refractory period.
//
// Sits between nn_seq (one decision per inference, `valid` pulse + `pos` = class 1)
// and the UART/LED. Bit-exact with hardware/ml/wakegate.py:
//
//   if (refr > 0)  { refr--; cnt = 0; }                    // refractory: ignore window
//   else if (pos)  { cnt++; if (cnt == N_CONSEC) { fire; cnt = 0; refr = REFRACT; } }
//   else           cnt = 0;
//
// N_CONSEC = 1, REFRACT = 0 is a pass-through. The refractory period is counted in
// inference results (one per 8 audio frames = ~128 ms in mic mode), so the default
// REFRACT = 16 is ~2 s. `fire` is a one-clock pulse, registered (1 clk after `valid`).
`default_nettype none

module wake_gate #(
    parameter N_CONSEC = 2,      // consecutive positive windows required (>= 1)
    parameter REFRACT  = 16      // windows ignored after a wake event (>= 0)
)(
    input  wire clk,
    input  wire rst_n,
    input  wire valid,           // one-cycle pulse: `pos` is a new decision
    input  wire pos,
    output reg  fire
);
    localparam CW = (N_CONSEC <= 1) ? 1 : $clog2(N_CONSEC + 1);
    localparam RW = (REFRACT  <= 1) ? 1 : $clog2(REFRACT + 1);

    localparam [RW-1:0] REFRACT_V = REFRACT;
    reg [CW-1:0] cnt;
    reg [RW-1:0] refr;

    wire in_refr = (refr != 0);
    wire [CW:0] cnt_inc = {1'b0, cnt} + 1'b1;
    wire hit = valid && !in_refr && pos && (cnt_inc >= N_CONSEC);

    always @(posedge clk) begin
        if (!rst_n) begin
            cnt  <= {CW{1'b0}};
            refr <= {RW{1'b0}};
            fire <= 1'b0;
        end else begin
            fire <= hit;
            if (valid) begin
                if (in_refr) begin
                    refr <= refr - 1'b1;
                    cnt  <= {CW{1'b0}};
                end else if (pos) begin
                    if (hit) begin
                        cnt  <= {CW{1'b0}};
                        refr <= REFRACT_V;
                    end else begin
                        cnt <= cnt_inc[CW-1:0];
                    end
                end else begin
                    cnt <= {CW{1'b0}};
                end
            end
        end
    end
endmodule

`default_nettype wire
