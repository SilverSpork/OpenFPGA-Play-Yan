
# OpenFPGA-Play-Yan

A Play-Yan core for the Analogue Pocket.

![Play-Yan with music files](https://i.imgur.com/yrPuDhX.png)

This is a core for the Game Boy Advance Play-Yan Cartridge. The Analogue Pocket was made for preserving older handhelds and their peripherals and keeping in that spirit, I thought the Play-Yan deserved a core. 

It mimics the Play-Yan Cartridge by making a "Virtual SD" and then using it to play media files. 
The Virtual SD maximum size is 4GB, but you can make multiple .pym files and load them whenever. 

The firmware is built into the core itself, ut you can still load the firmware if you want. IIRC, both firmware are compatible with Play-Yan and Play-Yan Micro. 

If you want Mario instead of the Play-Yan mascot, get the .ini file from the OEM Website of the internet archive. Then include it in your .pym compilation when making your virtual SD and it will be there. 

I have a preset for Handbrake for converting file to the Play-Yan. I will include it in the Tools Folder. 

Also, I will include the python script needed to make the virtual SD. 

I know there are other MP3 cores out there, but this is another option. 
I believe Play-Yan has internal games and can be found on the Archive. 

Any Bugs let me know. 

# How To Use
1. Install the core into your Pocket's SD.
2. Add whatever Media file you want on your Virtual SD.
3. Run "make_playa_Media.py" Script
4. Place your .pym file (Virtual SD) in the Assets folder of your Pocket's SD.
5. Boot up Play-Yan Rom. It should then let you select your Virtual SD files and it should boot up. 

Disclaimer: The core was made with the aide of Artificial Intelligence. No ROMS or proprietary data are provided in this core. 
