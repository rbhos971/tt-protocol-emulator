`default_nettype none

module fifo #(
    parameter AW = 3
) (
    input wire clk,
    input wire rst_n,
    input wire clr,
    input wire push,
    input wire [15:0] wdata,
    input wire pop,
    output wire [15:0] rdata,
    output wire full,
    output wire empty,
    output wire one
);

  reg [15:0] mem [0:(1 << AW) - 1];
  reg [AW:0] wptr;
  reg [AW:0] rptr;

  assign empty = (wptr == rptr);
  assign full = (wptr[AW-1:0] == rptr[AW-1:0]) && (wptr[AW] != rptr[AW]);
  assign rdata = mem[rptr[AW-1:0]];
  wire [AW:0] count = wptr - rptr;
  assign one = (count == {{AW{1'b0}}, 1'b1});

  always @(posedge clk) begin
    if (!rst_n || clr) begin
      wptr <= {(AW + 1){1'b0}};
      rptr <= {(AW + 1){1'b0}};
    end else begin
      if (push && !full) begin
        mem[wptr[AW-1:0]] <= wdata;
        wptr <= wptr + 1'b1;
      end
      if (pop && !empty) rptr <= rptr + 1'b1;
    end
  end

endmodule
