// RealDigital Blackboard (Zynq XC7Z007S, PL only) wrapper: Pmod I2S mic -> audio_fe -> nn_seq -> UART 'W'.
// Same function as basys3_top; only the board I/O differs (see constraints/blackboard.xdc).
//
//   sw[7] = 1 : MIC mode (SPH0645 on iris_mic_pmod, Pmod A). An inference starts every 8 audio
//               frames (~126 ms) once 640 ms of audio has been collected.
//   sw[7] = 0 : DEMO mode (no microphone). A canned feature vector is fed to the trained network
//               every ~10.5 ms: sw[0] = 0 -> non-keyword (no wake), sw[0] = 1 -> keyword (wake).
//   Only sw[0..7] are used: sw[8..11] share nets with the VGA/DVI connector per the master XDC.
//
// Outputs: UART 'W' (0x57) 115200 8N1 on Pmod B pin 1 (a 3.3 V USB-UART adapter is needed: the
// board's USB-UART is wired to the Zynq PS, not to the PL; see hardware/docs/bringup-blackboard.md).
//   led[0] = wake latch (btn[0] clears), led[1] = feature window computed (stretched),
//   led[2] = front-end overrun (latched), led[3] = mic mode,
//   led[9:4] = mic peak level thermometer (peak |sample| over ~0.5 s, thresholds 2^6 2^7 2^8 2^10 2^11 2^13).
//   7-seg = number of 'W' frames sent since reset, 4 hex digits (common anode; segments and anodes active low).
//
// The PL clock is the board's own 100 MHz oscillator on H16; the PS7 is NOT instantiated or needed.

`default_nettype none

module blackboard_top #(
    parameter WEIGHT_FILE_W1 = "w1.mem",
    parameter WEIGHT_FILE_W2 = "w2.mem",
    parameter BIAS_FILE_B1   = "b1.mem",
    parameter BIAS_FILE_B2   = "b2.mem",
    parameter DEMO_POS_FILE  = "demo_feat_pos.mem",
    parameter DEMO_NEG_FILE  = "demo_feat_neg.mem",
    parameter SIN_FILE       = "sin_rom.mem",
    parameter HANN_FILE      = "hann_rom.mem",
    parameter SHIFT1         = 13,   // quantize.py:SHIFT1 (keep equal to basys3_top)
    parameter WAKE_N_CONSEC  = 2,
    parameter WAKE_REFRACT   = 16,
    parameter BCLK_HALF      = 48    // BCLK = 100 MHz / (2*48) = 1.0417 MHz, fs = 16.28 kHz
)(
    input  wire        clk,        // 100 MHz PL oscillator, H16
    input  wire [3:0]  btn,        // btn[0] = reset (active high)
    input  wire [7:0]  sw,
    input  wire        i2s_sd,     // Pmod A pin 1 (JA1_P) <- mic DATA
    output wire        i2s_bclk,   // Pmod A pin 2 (JA1_N) -> mic CLK
    output wire        i2s_ws,     // Pmod A pin 3 (JA2_P) -> mic WS
    output wire        uart_tx,    // Pmod B pin 1 (JB1_P)
    output wire [9:0]  led,
    output wire [3:0]  seg_an,     // active low
    output wire [7:0]  seg_cat     // {dp,g,f,e,d,c,b,a}, active low
);
    wire rst_btn  = btn[0];
    wire rst_n    = ~rst_btn;
    wire mic_mode = sw[7];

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

    wire led_wake;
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
    wire [5:0] level;
    assign level[0] = (peak_held >= (16'd1 << 6));
    assign level[1] = (peak_held >= (16'd1 << 7));
    assign level[2] = (peak_held >= (16'd1 << 8));
    assign level[3] = (peak_held >= (16'd1 << 10));
    assign level[4] = (peak_held >= (16'd1 << 11));
    assign level[5] = (peak_held >= (16'd1 << 13));

    assign led = {level, mic_mode, fe_overrun, (fe_stretch != 0), led_wake};

    // ---------------- 7-seg: count of 'W' frames ----------------
    // A new frame is a falling edge of uart_tx after >= 5000 idle-high cycles (inside a 0x57 frame the
    // longest high run is 3 bit times = 2604 cycles; frames are >= ~190 ms apart).
    reg        tx_q = 1'b1;
    reg [12:0] idle = 13'd0;
    reg [15:0] wake_count = 16'd0;
    always @(posedge clk) begin
        if (!rst_n) begin
            tx_q <= 1'b1; idle <= 13'd0; wake_count <= 16'd0;
        end else begin
            tx_q <= uart_tx;
            if (uart_tx) begin
                if (idle != 13'd8191) idle <= idle + 13'd1;
            end else begin
                idle <= 13'd0;
            end
            if (tx_q && !uart_tx && idle >= 13'd5000) wake_count <= wake_count + 16'd1;
        end
    end

    reg [17:0] scan = 18'd0;
    always @(posedge clk) scan <= scan + 18'd1;   // 4 digits, ~380 Hz refresh
    wire [1:0] dsel = scan[17:16];
    wire [3:0] nib  = (dsel == 2'd0) ? wake_count[3:0]  :
                      (dsel == 2'd1) ? wake_count[7:4]  :
                      (dsel == 2'd2) ? wake_count[11:8] : wake_count[15:12];
    reg  [6:0] seg_on;                             // {g..a}, 1 = lit
    always @* begin
        case (nib)
            4'h0: seg_on = 7'b0111111; 4'h1: seg_on = 7'b0000110;
            4'h2: seg_on = 7'b1011011; 4'h3: seg_on = 7'b1001111;
            4'h4: seg_on = 7'b1100110; 4'h5: seg_on = 7'b1101101;
            4'h6: seg_on = 7'b1111101; 4'h7: seg_on = 7'b0000111;
            4'h8: seg_on = 7'b1111111; 4'h9: seg_on = 7'b1101111;
            4'hA: seg_on = 7'b1110111; 4'hB: seg_on = 7'b1111100;
            4'hC: seg_on = 7'b0111001; 4'hD: seg_on = 7'b1011110;
            4'hE: seg_on = 7'b1111001; default: seg_on = 7'b1110001;
        endcase
    end
    assign seg_cat = {1'b1, ~seg_on};              // dp off
    assign seg_an  = ~(4'b0001 << dsel);

endmodule

`default_nettype wire
