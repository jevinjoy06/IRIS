// I2S master/receiver for one SPH0645LM4H MEMS microphone (iris_mic_pmod board).
//
// Datasheet (Knowles SPH0645LM4H-B Rev C) facts this implements:
//   - the mic is an I2S SLAVE: the FPGA must drive BCLK and WS
//   - BCLK 1.024 .. 4.096 MHz (period 244..977 ns), WS = BCLK/64, so fs = BCLK/64
//     (16 kHz at 1.024 MHz). WS must change on the FALLING edge of BCLK
//   - I2S format, MSB delayed one BCLK after WS changes, 24-bit two's complement,
//     MSB first (18 bits of precision, low bits zero), data launched on the
//     rising BCLK edge (tsr), so it is stable around the falling edge
//   - SELECT pin low (R1 0 ohm to GND on iris_mic_pmod) -> mic drives DATA while
//     WS = 0 (left slot), tri-states while WS = 1. Right slot is ignored here.
//   - recommended 100k pull-down on DATA (PULLDOWN in basys3.xdc)
//
// Clocking: BCLK = clk / (2*BCLK_HALF). Default BCLK_HALF = 48 -> BCLK =
// 1.0417 MHz, fs = 16.276 kHz at clk = 100 MHz (inside the datasheet range).
// SD is sampled on the falling edge of BCLK (mid-bit; data launched on the
// previous rising edge has settled), through a 2-FF synchroniser.
//
// MSB_DELAY = 1 is the datasheet alignment (MSB sampled at the first falling
// edge after the WS edge). If the bring-up capture shows doubled amplitude or
// odd LSBs try MSB_DELAY = 0 or 2 (see docs/bringup.md).
`default_nettype none

module i2s_rx #(
    parameter BCLK_HALF = 48,
    parameter MSB_DELAY = 1
)(
    input  wire        clk,
    input  wire        rst_n,
    output reg         bclk,
    output reg         ws,
    input  wire        sd,
    output reg [23:0]  sample,       // two's complement, MSB-aligned 24-bit word
    output reg         sample_valid  // 1 clk pulse per sample (left slot)
);
    reg [15:0] div;
    reg [5:0]  c;          // falling edges since the frame counter wrapped
    reg        sd_m, sd_s;
    reg [22:0] sr;

    wire fall = bclk && (div == BCLK_HALF - 1);   // bclk is about to go 1 -> 0
    wire [5:0] c_next = c + 6'd1;
    wire [5:0] first_c = MSB_DELAY - 1;
    wire [5:0] last_c  = MSB_DELAY + 22;

    always @(posedge clk) begin
        sd_m <= sd;
        sd_s <= sd_m;
        if (!rst_n) begin
            div <= 16'd0; bclk <= 1'b0; ws <= 1'b0; c <= 6'd0;
            sr <= 23'd0; sample <= 24'd0; sample_valid <= 1'b0;
        end else begin
            sample_valid <= 1'b0;
            if (div == BCLK_HALF - 1) begin
                div  <= 16'd0;
                bclk <= ~bclk;
            end else begin
                div <= div + 16'd1;
            end
            if (fall) begin
                ws <= c_next[5];            // WS changes on the falling BCLK edge
                c  <= c_next;
                // left slot: ws (pre-update) == 0 for c = 0..31
                if (!ws && c >= first_c && c <= last_c) begin
                    sr <= {sr[21:0], sd_s};
                    if (c == last_c) begin
                        sample       <= {sr, sd_s};
                        sample_valid <= 1'b1;
                    end
                end
            end
        end
    end
endmodule
`default_nettype wire
