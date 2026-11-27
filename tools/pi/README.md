# Recording on a Raspberry Pi

The recorder needs only Python 3 (no extra packages) and a network
connection, so any Raspberry Pi from the Pi 2 on is plenty. It runs as a service:
one folder per day (it stops at 03:00 and starts again with that day's
timetable), restarting itself after crashes and power cuts.

Storage: about 200–300 MB a day, so a 16 GB card holds several weeks.

## 1. Set up the Pi

Wi-Fi: the Pi 3 and later have it built in (the Pi 3 Model B only on
2.4 GHz, which almost every home router also offers). The Pi 2 needs an
Ethernet cable or a USB Wi-Fi dongle.

Flash **Raspberry Pi OS Lite** with Raspberry Pi Imager (choose your Pi model
and it offers the right version). In its settings, set a hostname
(e.g. `buspi`), a username and password, your Wi-Fi network, and turn on SSH. Boot the Pi, then from your PC:

    ssh <username>@buspi.local

## 2. Install the recorder

On the Pi:

    sudo apt update && sudo apt install -y git
    git clone https://github.com/yetAnotherEgirl/sheffield-buses.git ~/sheffield-buses

Add your Bus Open Data API key (it is typed hidden, and only stored on the Pi):

    mkdir -p ~/.config/open-bus
    read -rs KEY && printf '%s' "$KEY" > ~/.config/open-bus/bods_key && unset KEY
    chmod 600 ~/.config/open-bus/bods_key

## 3. Start the service

    mkdir -p ~/.config/systemd/user
    cp ~/sheffield-buses/tools/pi/open-bus-recorder.service ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now open-bus-recorder
    sudo loginctl enable-linger $USER    # keep running when logged out, and start at boot

Check it:

    systemctl --user status open-bus-recorder
    tail ~/sheffield-buses/recordings/*/log.txt

## Copying recordings to your PC

From the PC (only copies what's new):

    rsync -av <username>@buspi.local:sheffield-buses/recordings/ ~/Projects/open-bus-app/recordings/

Free space on the Pi with `df -h`; delete old day folders from
`~/sheffield-buses/recordings/` once they're copied.

## Updating

    cd ~/sheffield-buses && git pull && systemctl --user restart open-bus-recorder

Stopping for good: `systemctl --user disable --now open-bus-recorder`.
