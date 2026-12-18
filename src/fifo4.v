`default_nettype none

module fifo4 (
    input wire clk,
    input wire rst_n,
    input wire clr,
    input wire push,
    input wire [15:0] wdata,
    input wire pop,
    output wire [15:0] rdata,
    output wire full,
    output wire empty
);

  reg [15:0] mem [0:3];
  reg [2:0] wptr;
  reg [2:0] rptr;

  assign empty = (wptr == rptr);
  assign full = (wptr[1:0] == rptr[1:0]) && (wptr[2] != rptr[2]);
  assign rdata = mem[rptr[1:0]];

  always @(posedge clk) begin
    if (!rst_n || clr) begin
      wptr <= 3'd0;
      rptr <= 3'd0;
    end else begin
      if (push && !full) begin
        mem[wptr[1:0]] <= wdata;
        wptr <= wptr + 3'd1;
      end
      if (pop && !empty) rptr <= rptr + 3'd1;
    end
  end

endmodule
