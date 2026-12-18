`default_nettype none

module uart_tx #(
    parameter CLKS_PER_BIT = 521
) (
    input wire clk,
    input wire rst_n,
    input wire start,
    input wire [7:0] data,
    output wire tx,
    output wire busy
);

  reg [9:0] shift;
  reg [3:0] bit_cnt;
  reg [9:0] clk_cnt;

  assign tx = shift[0];
  assign busy = (bit_cnt != 4'd0);

  always @(posedge clk) begin
    if (!rst_n) begin
      shift <= 10'h3ff;
      bit_cnt <= 4'd0;
      clk_cnt <= 10'd0;
    end else if (!busy) begin
      if (start) begin
        shift <= {1'b1, data, 1'b0};
        bit_cnt <= 4'd10;
        clk_cnt <= CLKS_PER_BIT - 1;
      end
    end else if (clk_cnt == 10'd0) begin
      shift <= {1'b1, shift[9:1]};
      bit_cnt <= bit_cnt - 4'd1;
      clk_cnt <= CLKS_PER_BIT - 1;
    end else begin
      clk_cnt <= clk_cnt - 10'd1;
    end
  end

endmodule
