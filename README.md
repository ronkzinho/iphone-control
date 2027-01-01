# iphone-control

Lets Claude Code (or any script) control a real iPhone from a computer, in the background: screenshots, taps, swipes, typing, opening apps and links. No jailbreak, no app on the phone and no window on the computer. It is a small local server on top of [pymobiledevice3](https://github.com/doronz88/pymobiledevice3).

## Set it up

Clone this repo, open Claude Code in the folder and say: **"set this up for my iPhone"**. The steps are in [CLAUDE.md](CLAUDE.md).

You need:
- a computer with Python 3 and, on Windows, Apple's drivers (install "Apple Devices" or iTunes)
- a USB cable, for the first pairing
- Developer Mode on the iPhone (Claude will guide you)

Tested on Windows 11 with an iPhone 17 on iOS 27.2.1. Other combinations are untested.

## Safety

- Setup creates a pairing key in `~/.pymobiledevice3/`. **Anyone who has that file and can reach your phone over the network can control it.** Never share, commit or upload it.
- To cut access: iPhone Settings > Developer > paired computers, and remove the entry.
- The server only listens on your own computer and refuses requests coming from web pages. Other programs on the computer can still use it, so stop it when you're done.
- Actions happen on the phone's real screen and accounts. Read what Claude is about to do before it sends, buys or deletes anything.
