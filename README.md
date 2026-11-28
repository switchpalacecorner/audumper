# audumper

Dump data from AU phones using a standard AU data USB cable.
Most models use a bug in the Picsel Document Viewer.
The tool pushes two documents over the standard USB data link, then listens for the dump data.
Opening the two documents in order triggers the dump.

Some models don't need the Picsel bug, and can just dump over the USB directly with no other steps.
use "--p MODEL --help" to see available commands and usage for a model.

Currently supported:

W47T, W53CA, W43S, W63SH, CA003, CA004, SH002, CAY01 (G'zOne Type X)

## Install

Linux only, and sudo is needed for raw USB access. Set up a virtual
environment in the tool directory:

```
sudo python3 -m venv .venv
sudo .venv/bin/pip install -r requirements.txt
```

## Usage

```
sudo .venv/bin/python audumper.py --list
sudo .venv/bin/python audumper.py --p MODEL COMMAND
```

A model and a command are both required. to see info for a model, use:

```
sudo .venv/bin/python audumper.py --p MODEL --help
```

this will show installed commands, location of USB settings, USB mode to select, and where
the pushed files appear.

## Prep on the phone

Before starting a dump:

- Most AU data cables do not provide power. Make sure the battery is fully charged, or run the phone off a power supply.
- USB mode set to *data transfer*, not mass storage. using --help and --p to specify a model will tell you the
  specific location and name of the setting for the model.
- sitting at standby, with no UI already open. Having a menu open usually blocks transfer

## For Picsel Models (most)
The tool pushes both files and then begins listening for the dump data to come back.
The tool will tell you where to find them, since not every model puts them in the same place.
Whichever folder they're in, they should always appear at the top.
If you have trouble finding them (or finding the usb settings), most of these phones have an English setting which should make it easier.
The two files are named after the command, so dump_nand pushes NAND01 and NAND02.
Open the 01 file first (the document should just open and not do anything, this is correct).
Close that document, then open the 02 file. The dump should then begin on the terminal,
do not touch the phone until it finishes.
Don't touch *anything* after pressing ok to open the second file. You may get a render error, that's
expected and you should just leave the error popup open while the dump proceeds. The phone will probably
fall asleep and blank the screen during the dump, this is also fine
At the end, the phone should be powered down.

Always power cycle the phone before running another payload. The documents will be left behind
and can be deleted through the phone UI.

## For non-Picsel Models (currently just W63SH)
The tool will set a persistent maintenance flag to enable access to factory commands, and then dump the filesystem over usb.

## Re-running without pushing

The documents stay on the phone after a run, so a retry or a rerun only needs to listen without a fresh push first:

```
sudo .venv/bin/python audumper.py --p MODEL COMMAND --no-push
```

## Other options

```
-v, --verbose   log more USB details. Useful for debugging if your dump is failing
--out DIR       where to create the run folder. Not required, default is in this directory alongside the script.
--framesize N   override the model manifest's frame size.
```
