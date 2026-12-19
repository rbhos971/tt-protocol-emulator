`default_nettype none

module host_if (
    input wire clk,
    input wire rst_n,
    input wire hcs_n,
    input wire hsck,
    input wire hmosi,
    output wire hmiso,
    output reg [3:0] run,
    output reg [3:0] restart,
    output reg [7:0] start_pc,
    output reg [1:0] lane,
    output reg cfg_we,
    output reg [3:0] cfg_addr,
    output reg fp_we,
    output reg [3:0] fp_cfg,
    output reg [7:0] hirq_set,
    output reg [7:0] hirq_clr,
    input wire [7:0] irq_flags,
    output reg [15:0] cfg_wdata,
    output reg txf_push,
    output reg [15:0] txf_wdata,
    input wire [3:0] txf_full,
    input wire [3:0] txf_empty,
    output reg rxf_pop,
    input wire [63:0] rxf_rdata,
    input wire [3:0] rxf_full,
    input wire [3:0] rxf_empty,
    input wire [3:0] stuff_err,
    output reg sram_men,
    output reg sram_wen,
    output reg [7:0] sram_addr,
    output reg [15:0] sram_din,
    input wire [63:0] sram_dout
);

  reg [1:0] cs_s;
  reg [2:0] sck_s;
  reg [1:0] mosi_s;

  always @(posedge clk) begin
    if (!rst_n) begin
      cs_s <= 2'b11;
      sck_s <= 3'b000;
      mosi_s <= 2'b00;
    end else begin
      cs_s <= {cs_s[0], hcs_n};
      sck_s <= {sck_s[1:0], hsck};
      mosi_s <= {mosi_s[0], hmosi};
    end
  end

  wire cs_act = ~cs_s[1];
  wire rise = sck_s[1] & ~sck_s[2];
  wire fall = ~sck_s[1] & sck_s[2];

  reg [2:0] bitcnt;
  reg [6:0] sh;
  reg [7:0] miso_sr;
  reg [2:0] idx;
  reg [7:0] cmd;
  reg [7:0] b1;
  reg [7:0] b2;
  reg [15:0] resp;
  reg [1:0] rd_wait;
  reg [7:0] st_cap;

  wire [7:0] nb = {sh, mosi_s[1]};
  wire [7:0] op = cmd[7] ? cmd : {cmd[7:4], 2'b00, cmd[1:0]};
  wire [7:0] nb_op = nb[7] ? nb : {nb[7:4], 2'b00, nb[1:0]};
  wire [1:0] nb_lane = nb[7] ? 2'd0 : nb[3:2];

  wire [15:0] rx_word = rxf_rdata[{nb_lane, 4'd0} +: 16];
  wire [15:0] sram_word = sram_dout[{lane, 4'd0} +: 16];
  wire [7:0] status = {2'd0, stuff_err[nb_lane], run[nb_lane], rxf_full[nb_lane], rxf_empty[nb_lane], txf_full[nb_lane], txf_empty[nb_lane]};

  assign hmiso = miso_sr[7];

  always @(posedge clk) begin
    if (!rst_n) begin
      run <= 4'd0;
      restart <= 4'd0;
      start_pc <= 8'd0;
      lane <= 2'd0;
      cfg_we <= 1'b0;
      cfg_addr <= 4'd0;
      fp_we <= 1'b0;
      fp_cfg <= 4'd0;
      hirq_set <= 8'd0;
      hirq_clr <= 8'd0;
      cfg_wdata <= 16'd0;
      txf_push <= 1'b0;
      txf_wdata <= 16'd0;
      rxf_pop <= 1'b0;
      sram_men <= 1'b0;
      sram_wen <= 1'b0;
      sram_addr <= 8'd0;
      sram_din <= 16'd0;
      bitcnt <= 3'd0;
      sh <= 7'd0;
      miso_sr <= 8'd0;
      idx <= 3'd0;
      cmd <= 8'd0;
      b1 <= 8'd0;
      b2 <= 8'd0;
      resp <= 16'd0;
      rd_wait <= 2'd0;
      st_cap <= 8'd0;
    end else begin
      restart <= 4'd0;
      fp_we <= 1'b0;
      hirq_set <= 8'd0;
      hirq_clr <= 8'd0;
      cfg_we <= 1'b0;
      txf_push <= 1'b0;
      rxf_pop <= 1'b0;
      sram_men <= 1'b0;
      sram_wen <= 1'b0;
      if (rd_wait != 2'd0) rd_wait <= rd_wait - 2'd1;
      if (rd_wait == 2'd1) resp <= sram_word;
      if (!cs_act) begin
        bitcnt <= 3'd0;
        idx <= 3'd0;
        miso_sr <= 8'd0;
      end else if (rise) begin
        sh <= nb[6:0];
        bitcnt <= bitcnt + 3'd1;
        if (bitcnt == 3'd7) begin
          if (idx != 3'd7) idx <= idx + 3'd1;
          case (idx)
            3'd0: begin
              cmd <= nb;
              lane <= nb_lane;
              st_cap <= status;
              case (nb_op)
                8'h30: run[nb_lane] <= 1'b1;
                8'h31: run[nb_lane] <= 1'b0;
                8'h32: begin
                  restart[nb_lane] <= 1'b1;
                  start_pc <= 8'd0;
                end
                8'h50: begin
                  resp <= rxf_empty[nb_lane] ? 16'd0 : rx_word;
                  rxf_pop <= ~rxf_empty[nb_lane];
                end
                8'h60: resp <= {status, irq_flags};
                default: ;
              endcase
            end
            3'd1: begin
              b1 <= nb;
              case (op)
                8'h33: begin
                  restart[lane] <= 1'b1;
                  start_pc <= nb;
                end
                8'h71: begin
                  sram_men <= 1'b1;
                  sram_addr <= nb;
                  rd_wait <= 2'd2;
                end
                8'h80: run <= run | nb[3:0];
                8'h81: run <= run & ~nb[3:0];
                8'h82: begin
                  restart <= nb[3:0];
                  start_pc <= 8'd0;
                end
                8'h83: begin
                  fp_we <= 1'b1;
                  fp_cfg <= nb[3:0];
                end
                8'h84: hirq_set <= nb;
                8'h85: hirq_clr <= nb;
                default: ;
              endcase
            end
            3'd2: begin
              b2 <= nb;
              if (op == 8'h40) begin
                txf_push <= 1'b1;
                txf_wdata <= {b1, nb};
              end
            end
            3'd3: begin
              case (op)
                8'h20: begin
                  cfg_we <= 1'b1;
                  cfg_addr <= b1[3:0];
                  cfg_wdata <= {b2, nb};
                end
                8'h10, 8'h70: begin
                  sram_men <= 1'b1;
                  sram_wen <= 1'b1;
                  sram_addr <= b1;
                  sram_din <= {b2, nb};
                end
                default: ;
              endcase
            end
            default: ;
          endcase
          if (idx == 3'd1 && op == 8'h50) miso_sr <= st_cap;
          else if (idx == 3'd2) miso_sr <= resp[15:8];
          else if (idx == 3'd3) miso_sr <= resp[7:0];
          else miso_sr <= 8'd0;
        end
      end else if (fall && bitcnt != 3'd0) begin
        miso_sr <= {miso_sr[6:0], 1'b0};
      end
    end
  end

endmodule
