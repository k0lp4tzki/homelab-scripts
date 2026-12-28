#!/bin/bash
# Copies the .Xauthority file of a login user to the oracle user, so that GUI
# installers work after "su - oracle". Run as root with DISPLAY set.
# Usage: SOURCE_USER=jane ./sync-xauthority.sh
SOURCE_USER="${SOURCE_USER:?set SOURCE_USER to the user who is logged in}"
SOURCE_XAUTH="/home/$SOURCE_USER/.Xauthority"
TARGET_XAUTH="/home/oracle/.Xauthority"
 
# check for current user and DISPLAY_VAR
if [ "$USER" == "root" ] && [ -n "$DISPLAY" ]; then
    if [ -f "$SOURCE_XAUTH" ]; then
        # copy .Xauthority file
        cp "$SOURCE_XAUTH" "$TARGET_XAUTH"
        chown oracle:oinstall "$TARGET_XAUTH"
    else
        echo "Warning: $SOURCE_XAUTH does not exist or is not readable."
    fi
fi
