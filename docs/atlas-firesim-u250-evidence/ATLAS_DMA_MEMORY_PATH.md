# Atlas DMA memory path in `FireSimEE290TetheredConfig`

This note answers one question: where do Atlas DMA requests go on the
physical DMA25 U250 target? It is a read-only reading of the pinned sources
and of the generated SystemVerilog used for the DMA25 bitstream
(`FireSim-generated.sv`, SHA `11abaa2e…`, as3
`u250_15_dma25/build/design/`).

## Path

1. **Atlas DMA engine.**
   - Sources: `generators/atlas-npu/src/main/scala/atlas/common/DmaParams.scala`
     and `.../diplomatic/memory/DMA.scala`.
   - Requests are 32-byte TileLink beats: `beatBytes = 32`, `maxInFlight = 64`
     beats, 8 command slots, at most 4 KiB per command.
   - The address is `Cat(dmaBaseReg, reg)`.
   - DMA25 counts these requests as single-beat `Get32` and `PutFull32`.
2. **ChipTop0 system bus.** The bus is 256 bits wide
   (`WithSystemBusWidth(256)` in `AtlasConfigs.scala`
   `EE290SimPeripheralConfig`).
3. **ChipTop0 coherence manager.**
   - `WithBroadcastManager` (`config/fragments/SubsystemFragments.scala`)
     installs a `TLBroadcast` hub. ChipTop0 has no L2.
   - `BroadcastParams.nTrackers` defaults to 4
     (`rocket-chip/.../subsystem/BankedCoherenceParams.scala`), and
     `BankedCoherenceParams.nBanks` defaults to 1.
   - The generated SV confirms this: `DigitalTop → coh_wrapper
     (CoherenceManagerWrapper) → TLBroadcast`, with
     `TLBroadcastTracker`…`_3`.
   - This hub probes the host core's L1. Job 4084 confirmed that the hub
     keeps the host cache coherent with Atlas DMA.
4. **ChipTop0 memory bus to the SerialTL manager.**
   - ChipTop0 has `WithNoMemPort`, so there is no direct memory port.
   - The `WithEE290TapeoutPeripherals` SerialTL manager maps
     `0x8000_0000 + 32 GiB` with `slaveWhere = MBUS`.
   - Its PHY is `DecoupledExternalSyncSerialPhyParams(phitWidth = 32,
     flitWidth = 32)` (`AtlasConfigs.scala`).
   - Generated SV: `SerialTL0ClockSinkDomain → TLSerdesser_serial_tl_0`.
5. **Tethered link.** `WithMultiChipSerialTL(0, 1)` (`TargetConfigs.scala`
   `FireSimEE290TetheredConfig`) connects ChipTop0 to the coreless bringup
   host, ChipTop1.
   - ChipTop1's PHY is `DecoupledInternalSyncSerialPhyParams(phitWidth = 32,
     flitWidth = 32, freqMHz = 500)` (`EE290BringupHostConfig`).
   - The link is therefore 32 bits per direction at 500 MHz: 4 B/cycle raw
     before TileLink-serial header flits.
6. **ChipTop1.**
   - The SerialTL client feeds ChipTop1's system bus.
   - ChipTop1 has a **second** `TLBroadcast` hub, also with 4 trackers
     (generated SV: `DigitalTop_1 → coh_wrapper → TLBroadcast_1`,
     `TLBroadcastTracker_4`…`_7`).
   - From there the request goes to the memory bus, then the AXI4 memory port
     (`WithExtMemSize(16 GiB)`), then the FASED `FRFCFS16GBQuadRank` DDR3
     model. The FASED bridge is the one in `FireSim-generated.const.h`.
7. **Clocking.** There is a single 500 MHz target clock: one `ClockInfo`,
   `clock_500.0MHz`. The buses, SerialTL and Atlas share it.

## Implication for the measured ~0.5 B/cycle

Each Atlas `Get32` or `PutFull32` is one 32-byte transaction. With at most
4 trackers in each broadcast hub, at most 4 such transactions can be
outstanding through the path. Under that cap, 0.5 B/cycle corresponds to a
round trip of about 4 × 32 / 0.5 ≈ 256 target cycles through:

- the hub,
- the SerialTL serdes in both directions,
- the second hub,
- and FASED.

That is consistent with the vision variants, which reach 0.42–0.51 B/cycle
whatever their DMA concurrency. The DMA engine allows 64 beats in flight,
so the engine itself is not the limit.

The DMA concurrency probe (packet 7) tests this directly. If the trackers
limit the path, the pipelined and serialized forms should reach about the
same bytes per cycle, near 0.5 B/cycle.
