// Basys 3 board-level wrapper: Pmod I2S mic -> audio_fe -> nn_seq -> UART 'W'.
//
//   sw[15] = 1 : MIC mode. Features come from the SPH0645 on iris_mic_pmod (Pmod JA)
//                through i2s_rx + audio_fe; an inference starts every 8 audio frames
//                (~126 ms) once 640 ms of audio has been collected.
//   sw[15] = 0 : DEMO mode (no microphone needed). A canned feature vector (taken
//                from the held-out test set) is fed to the trained network every
//                ~10.5 ms: sw[0] = 0 -> a non-keyword vector (no wake),
//                sw[0] = 1 -> a keyword vector (wake). Exercises nn_seq + UART + LED.
//
// Outputs: UART 'W' (0x57) at 115200 8N1 on the USB-UART (A18), LD0 = wake latch
// (BTNC clears), LD1 = feature window computed (stretched), LD2 = front-end overrun
// (latched), LD3 = mic mode, LD8..LD15 = mic input level bar (thermometer of the
// peak |sample| over ~0.5 s: 2^6 .. 2^13).
//
// Weights: rtl/weights/w1.mem w2.mem b1.mem b2.mem from hardware/ml/quantize.py;
// SHIFT1 below is patched by quantize.py (must match the trained network).

`default_nettype none

module basys3_top #(
    // Bare file names: Vivado resolves $readmemh names against the project sources
    // (add rtl/weights/*.mem as design sources). Simulation / yosys override these
    // with "rtl/weights/<name>" (see tb_basys3_*.v, sim/synth_check.sh).
    parameter WEIGHT_FILE_W1 = "w1.mem",
    parameter WEIGHT_FILE_W2 = "w2.mem",
    parameter BIAS_FILE_B1   = "b1.mem",
    parameter BIAS_FILE_B2   = "b2.mem",
    parameter DEMO_POS_FILE  = "demo_feat_pos.mem",
    parameter DEMO_NEG_FILE  = "demo_feat_neg.mem",
    parameter SIN_FILE       = "sin_rom.mem",
    parameter HANN_FILE      = "hann_rom.mem",
    parameter SHIFT1         = 13,   // quantize.py:SHIFT1
    // decision stage (wake_gate.v): N consecutive positive windows, then REFRACT
    // windows ignored (mic mode: 1 window = 128 ms; demo mode: ~10.5 ms).
    parameter WAKE_N_CONSEC  = 2,
    parameter WAKE_REFRACT   = 16,
    parameter BCLK_HALF      = 48   // BCLK = 100 MHz / (2*48) = 1.0417 MHz, fs = 16.28 kHz
)(
    input  wire        clk,        // 100 MHz, W5
    input  wire        rst_btn,    // BTNC, U18 (active high)
    input  wire [15:0] sw,
    input  wire        i2s_sd,     // Pmod JA1  <- mic DATA
    output wire        i2s_bclk,   // Pmod JA2  -> mic CLK
    output wire        i2s_ws,     // Pmod JA3  -> mic WS
    output wire        uart_tx,    // A18 (FPGA -> PC)
    output wire        led_wake,   // LD0
    output wire        led_fe,     // LD1
    output wire        led_ovr,    // LD2
    output wire        led_mic,    // LD3
    output wire [7:0]  led_level   // LD8..LD15
);
    wire rst_n = ~rst_btn;
    wire mic_mode = sw[15];

    // ---------------- microphone path ----------------
    wire [23:0] sample;
    wire        sample_valid;
    i2s_rx #(.BCLK_HALF(BCLK_HALF), .MSB_DELAY(1)) rx (
        .clk(clk), .rst_n(rst_n), .bclk(i2s_bclk), .ws(i2s_ws), .sd(i2s_sd),
        .sample(sample), .sample_valid(sample_valid));

    wire [639:0] mic_feat;
    wire         mic_valid, fe_overrun;
    audio_fe #(.SIN_FILE(SIN_FILE), .HANN_FILE(HANN_FILE)) fe (
        .clk(clk), .rst_n(rst_n), .sample16(sample[23:8]), .sample_valid(sample_valid),
        .feat_bus(mic_feat), .feat_valid(mic_valid), .overrun(fe_overrun));

    // ---------------- demo path ----------------
    reg signed [15:0] demo_pos [0:39];
    reg signed [15:0] demo_neg [0:39];
    initial begin
        $readmemh(DEMO_POS_FILE, demo_pos);
        $readmemh(DEMO_NEG_FILE, demo_neg);
    end
    reg [639:0] demo_feat;
    integer di;
    always @* begin
        for (di = 0; di < 40; di = di + 1)
            demo_feat[di*16 +: 16] = sw[0] ? demo_pos[di] : demo_neg[di];
    end

    reg [19:0] frame_cnt = 20'd0;
    reg        demo_start = 1'b0;
    always @(posedge clk) begin
        frame_cnt  <= frame_cnt + 20'd1;
        demo_start <= (frame_cnt == 20'd0);
    end

    wire [639:0] act_in = mic_mode ? mic_feat : demo_feat;
    wire         start  = mic_mode ? mic_valid : demo_start;

    iris_top #(
        .USE_SEQ(1),
        .WEIGHT_FILE_W1(WEIGHT_FILE_W1), .WEIGHT_FILE_W2(WEIGHT_FILE_W2),
        .USE_BIAS(1), .SHIFT1(SHIFT1),
        .BIAS_FILE_B1(BIAS_FILE_B1), .BIAS_FILE_B2(BIAS_FILE_B2),
        .WAKE_N_CONSEC(WAKE_N_CONSEC), .WAKE_REFRACT(WAKE_REFRACT)
    ) core (
        .clk(clk), .rst_btn(rst_btn), .act_in(act_in), .start(start),
        .uart_tx(uart_tx), .led_wake(led_wake));

    // ---------------- status LEDs ----------------
    reg [23:0] fe_stretch = 24'd0;
    always @(posedge clk) begin
        if (mic_valid) fe_stretch <= 24'hFFFFFF;
        else if (fe_stretch != 0) fe_stretch <= fe_stretch - 24'd1;
    end
    assign led_fe  = (fe_stretch != 0);
    assign led_ovr = fe_overrun;
    assign led_mic = mic_mode;

    // peak |sample16| over 2^13 samples (~0.5 s), shown as a thermometer
    wire [15:0] s16  = sample[23:8];
    wire [15:0] mag  = s16[15] ? (~s16 + 16'd1) : s16;
    reg  [15:0] peak = 16'd0, peak_held = 16'd0;
    reg  [12:0] pk_cnt = 13'd0;
    always @(posedge clk) begin
        if (sample_valid) begin
            pk_cnt <= pk_cnt + 13'd1;
            if (pk_cnt == 13'd8191) begin peak_held <= peak; peak <= 16'd0; end
            else if (mag > peak) peak <= mag;
        end
    end
    genvar gi;
    generate
        for (gi = 0; gi < 8; gi = gi + 1) begin : lvl
            assign led_level[gi] = (peak_held >= (16'd1 << (6 + gi)));
        end
    endgenerate

endmodule

`default_nettype wire
