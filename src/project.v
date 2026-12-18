/*
 * Copyright (c) 2026 Rohan Bhosale
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module tt_um_rbhos971_protoemu (
    input wire [7:0] ui_in,
    output wire [7:0] uo_out,
    input wire [7:0] uio_in,
    output wire [7:0] uio_out,
    output wire [7:0] uio_oe,
    input wire ena,
    input wire clk,
    input wire rst_n
);

  reg [2:0] s0, s1, s2;
  wire send_p = s0[1] & ~s0[2];
  wire write_p = s1[1] & ~s1[2];
  wire play_p = s2[1] & ~s2[2];

  always @(posedge clk) begin
    if (!rst_n) begin
      s0 <= 3'b000;
      s1 <= 3'b000;
      s2 <= 3'b000;
    end else begin
      s0 <= {s0[1:0], uio_in[0]};
      s1 <= {s1[1:0], uio_in[1]};
      s2 <= {s2[1:0], uio_in[2]};
    end
  end

  localparam IDLE = 3'd0, READ = 3'd1, WAIT = 3'd2, LOAD = 3'd3, SEND = 3'd4;

  reg [2:0] state;
  reg [8:0] wcnt;
  reg [7:0] rptr;
  reg [7:0] tx_data;
  reg tx_start;

  reg sram_men;
  reg sram_wen;
  reg [7:0] sram_addr;
  reg [7:0] sram_din;
  wire [15:0] sram_dout;

  wire tx;
  wire busy;

  always @(posedge clk) begin
    if (!rst_n) begin
      state <= IDLE;
      wcnt <= 9'd0;
      rptr <= 8'd0;
      tx_data <= 8'd0;
      tx_start <= 1'b0;
      sram_men <= 1'b0;
      sram_wen <= 1'b0;
      sram_addr <= 8'd0;
      sram_din <= 8'd0;
    end else begin
      tx_start <= 1'b0;
      sram_men <= 1'b0;
      sram_wen <= 1'b0;
      case (state)
        IDLE: begin
          if (send_p && !busy) begin
            tx_data <= ui_in;
            tx_start <= 1'b1;
          end else if (write_p && !wcnt[8]) begin
            sram_men <= 1'b1;
            sram_wen <= 1'b1;
            sram_addr <= wcnt[7:0];
            sram_din <= ui_in;
            wcnt <= wcnt + 9'd1;
          end else if (play_p && wcnt != 9'd0) begin
            rptr <= 8'd0;
            state <= READ;
          end
        end
        READ: begin
          sram_men <= 1'b1;
          sram_addr <= rptr;
          state <= WAIT;
        end
        WAIT: state <= LOAD;
        LOAD: begin
          tx_data <= sram_dout[7:0];
          tx_start <= 1'b1;
          state <= SEND;
        end
        SEND: begin
          if (!busy && !tx_start) begin
            if ({1'b0, rptr} + 9'd1 == wcnt) begin
              state <= IDLE;
            end else begin
              rptr <= rptr + 8'd1;
              state <= READ;
            end
          end
        end
        default: state <= IDLE;
      endcase
    end
  end

  RM_IHPSG13_1P_256x16_c2_bm_bist sram (
      .A_CLK(clk),
      .A_MEN(sram_men),
      .A_WEN(sram_wen),
      .A_REN(sram_men & ~sram_wen),
      .A_ADDR(sram_addr),
      .A_DIN({8'd0, sram_din}),
      .A_DLY(1'b1),
      .A_DOUT(sram_dout),
      .A_BM(16'h00FF),
      .A_BIST_CLK(1'b0),
      .A_BIST_EN(1'b0),
      .A_BIST_MEN(1'b0),
      .A_BIST_WEN(1'b0),
      .A_BIST_REN(1'b0),
      .A_BIST_ADDR(8'd0),
      .A_BIST_DIN(16'd0),
      .A_BIST_BM(16'd0)
  );

  uart_tx #(.CLKS_PER_BIT(521)) u_tx (
      .clk(clk),
      .rst_n(rst_n),
      .start(tx_start),
      .data(tx_data),
      .tx(tx),
      .busy(busy)
  );

  assign uo_out = {6'b0, busy, tx};
  assign uio_out = 8'b0;
  assign uio_oe = 8'b0;

  wire _unused = &{ena, uio_in[7:3], sram_dout[15:8], 1'b0};

endmodule
