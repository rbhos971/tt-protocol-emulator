`default_nettype none

module fastport (
    input wire clk,
    input wire rst_n,
    input wire [3:0] cfg,
    input wire cfg_we,
    input wire [4:0] pins,
    input wire tx_full,
    input wire rx_empty,
    input wire [15:0] rx_head,
    output reg push,
    output reg [15:0] wdata,
    output reg pop,
    output wire [1:0] lane,
    output wire active,
    output reg [4:0] uo
);

  reg [3:0] mode;
  reg [4:0] s1;
  reg [4:0] s2;
  reg s3;
  reg [1:0] cnt;
  reg [11:0] sr;

  assign lane = mode[1:0];
  assign active = mode[3];
  wire popmode = mode[2];
  wire ev = active && (s2[4] != s3);
  wire [3:0] nib = rx_head[{~cnt, 2'b00} +: 4];

  always @(posedge clk) begin
    if (!rst_n) begin
      mode <= 4'd0;
      s1 <= 5'd0;
      s2 <= 5'd0;
      s3 <= 1'b0;
      cnt <= 2'd0;
      sr <= 12'd0;
      push <= 1'b0;
      wdata <= 16'd0;
      pop <= 1'b0;
      uo <= 5'd0;
    end else begin
      s1 <= pins;
      s2 <= s1;
      s3 <= s2[4];
      push <= 1'b0;
      pop <= 1'b0;
      if (cfg_we) begin
        mode <= cfg;
        cnt <= 2'd0;
      end else if (ev) begin
        cnt <= cnt + 2'd1;
        sr <= {sr[7:0], s2[3:0]};
        if (cnt == 2'd3) begin
          if (popmode) pop <= 1'b1;
          else begin
            push <= 1'b1;
            wdata <= {sr, s2[3:0]};
          end
        end
      end
      uo <= popmode ? {rx_empty, rx_empty ? 4'd0 : nib} : {tx_full, 4'd0};
    end
  end

endmodule
