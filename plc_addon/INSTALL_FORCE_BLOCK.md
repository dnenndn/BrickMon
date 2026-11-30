# Optional force block – DB900 / FC900 / FC901

**Why it is needed.** S7 communication cannot force inputs or outputs on an S7-300. The CPU reloads the input image from the field at the start of every scan, and the program writes the outputs during the scan. A value written from a PC is therefore overwritten within milliseconds. STEP 7 has a "Force" function, but it is a programming-device service that only STEP 7 can use.

This add-on gives BRICKMON real forcing of inputs I0.0–I127.7 and outputs Q0.0–Q127.7. All program logic sees a forced input as if it came from the field.

## How it works
* **FC900** must be the *first* network of OB1. It runs a 1 s watchdog on the PC heartbeat, then applies `IB[n] := (IB[n] AND I_AND[n]) OR I_OR[n]`.
* **FC901** must be the *last* network of OB1. It applies the same masks to the outputs before they are written to the modules.
* The masks only act while `DB900.ENABLE = 1` **and** the PC heartbeat keeps changing. If BRICKMON, the PC or the network stops, forcing ends by itself after `TIMEOUT_S` (30 s).
* The FCs use clock memory **M50.5** (1 Hz). Your CPU already has clock memory byte MB50 configured; the symbol table shows "clock 1".
* The added cycle time is about 0.3 ms with no forces and about 1 ms while forcing.

## Installation (SIMATIC Manager, during a planned stop)
1. Back up the project (File → Archive).
2. Check that DB900, FC900 and FC901 are free. They are not used in the current program.
3. In the S7 program, go to *Sources* → right-click → *Insert New Object → External Source* and select `BRICKMON_FORCE.AWL`.
4. Open the source and run *File → Compile*. This creates DB900, FC900 and FC901 in *Blocks*. The project uses German mnemonics (U/O/E/A), and so does the source.
5. Open OB1:
   * Insert a **new first network**: `CALL FC 900`
   * Add a **new last network** at the end: `CALL FC 901`
6. Open OB100 (Complete Restart) and add a network: `CLR` / `= DB900.DBX0.0`. This ensures nothing is forced after a restart.
7. Download DB900, FC900, FC901, OB1 and OB100. Download DB900 **before** OB1.
8. In BRICKMON, go to *Watch & Force* → *Check again*. It should report "Force block detected".

## Test
With the line stopped and safe, force a harmless spare input (for example I40.0, marked LIBRE). Check it in STEP 7 "Monitor/Modify Variables". Then stop BRICKMON and confirm that the force disappears within 30 s.

## Removal
Delete the two CALL networks from OB1 and the OB100 network, then delete the three blocks.
