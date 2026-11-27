# Lunar Remastered Collection (`0100DCD01E9EE000`)

Update 1.0.3 (`v196608`). One application of three programs on SDK 18.3.2 (NVN, CRIWARE CPK archives, `subsdk0` = `NintendoSDK_movie`):

| Program | What it is | Here |
|---|---|---|
| 0, the launcher (this profile) | title/game selection menu (`data_l.cpk`) | runs on the Mac |
| 1, [Lunar: Silver Star Story Complete](../0100DCD01E9EE001/README.md) | `data.cpk`, `movie.cpk`; 558.8 MB `.bss` | boots from launcher; **open:** intermittent lower-left 2D background corruption in Remastered Mode |
| 2, [Lunar 2: Eternal Blue Complete](../0100DCD01E9EE002/README.md) | `data2.cpk`, `movie2.cpk`; 631.1 MB `.bss` | not yet tested |

## How it is one game

- **Profiles.** `programs` lists `1=0100DCD01E9EE001 2=0100DCD01E9EE002`; each sub-program sets `program_of` to `0100DCD01E9EE000` and has no row in the games table.
- **Switching.** Selecting a game in the launcher calls `oe::ExecuteProgram` with 20-byte launch parameters (e.g. `"-EN -R -VE -1ST"`).

## What it needs

| Setting | Where | Why |
|---|---|---|
| 4 GB layout: `mem_reserve 0x100000000`, `mem_alias 0x10000000`, `mem_stack 0x10000000`, `app_pool 0xCD500000`, `sys_resource 0x0` | `game.tsv` | `main.npdm` declares 0 MB system resource; `main` has 11.3 MB `.bss` |
| `modules main sdk` | `game.tsv` | `main` does not import `subsdk0` (`NintendoSDK_movie`) |
