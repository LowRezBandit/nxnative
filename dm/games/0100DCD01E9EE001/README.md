# Lunar: Silver Star Story Complete (`0100DCD01E9EE001`)

Program 1 of [Lunar Remastered Collection](../0100DCD01E9EE000/README.md) (update 1.0.3, `v196608`). SDK 18.3.2, NVN, CRIWARE (`data.cpk`, `movie.cpk`).

## Status

- **Mac:** boots from the launcher menu (`oe::ExecuteProgram(1, ...)`), plays opening video and enters gameplay.
- **Open:** intermittent image corruption on the lower-left quarter of the 2D background layer in Remastered Mode (under investigation).

## What it needs

| Setting | Where | Why |
|---|---|---|
| `program_of 0100DCD01E9EE000` | `game.tsv` | packed with the launcher |
| `modules main subsdk0 sdk` | `game.tsv` | `main` imports `subsdk0` (`NintendoSDK_movie`, `movie::SetCoreMask`) |
| `mem_reserve 0xe0000000`, `mem_alias 0x10000000`, `mem_stack 0x10000000`, `app_pool 0xCD500000`, `sys_resource 0x0` | `game.tsv` | `main.npdm` declares 0 MB system resource; `main` has 558.8 MB `.bss` |
