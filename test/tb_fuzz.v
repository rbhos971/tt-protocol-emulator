`default_nettype none
`timescale 1ns / 1ps

// One lane with a plain synchronous program RAM and the shared flag register,
// for differential fuzzing against the Python reference model (test_fuzz.py).
module tb_fuzz (
    input wire clk,
    input wire rst_n,
    input wire run,
    input wire restart,
    input wire cfg_we,
    input wire [3:0] cfg_addr,
    input wire [15:0] cfg_wdata,
    input wire txf_push,
    input wire [15:0] txf_wdata,
    input wire rxf_pop,
    input wire [7:0] pins_in
);
  reg [15:0] mem [0:255];
  reg [15:0] rdata;
  reg [7:0] flags;
  wire [7:0] imem_addr;
  wire [7:0] irq_set;
  wire [7:0] irq_clr;
  wire [7:0] pins_out;
  wire [7:0] pins_oe;
  wire [15:0] rxf_rdata;
  wire txf_full, txf_empty, rxf_full, rxf_empty, stuff_err;

  always @(posedge clk) rdata <= mem[imem_addr];
  always @(posedge clk) flags <= !rst_n ? 8'd0 : ((flags & ~irq_clr) | irq_set);

  pe_core #(.RCV(1)) u_core (
      .clk(clk),
      .rst_n(rst_n),
      .run(run),
      .restart(restart),
      .start_pc(8'd0),
      .imem_addr(imem_addr),
      .imem_rdata(rdata),
      .cfg_we(cfg_we),
      .cfg_addr(cfg_addr),
      .cfg_wdata(cfg_wdata),
      .txf_push(txf_push),
      .txf_wdata(txf_wdata),
      .txf_full(txf_full),
      .txf_empty(txf_empty),
      .rxf_pop(rxf_pop),
      .rxf_rdata(rxf_rdata),
      .rxf_full(rxf_full),
      .rxf_empty(rxf_empty),
      .pins_in(pins_in),
      .irq_in(flags),
      .irq_set(irq_set),
      .irq_clr(irq_clr),
      .pins_out(pins_out),
      .pins_oe(pins_oe),
      .stuff_err_o(stuff_err)
  );
endmodule
