#!/bin/zsh
set -e

TARGET_DIR="$HOME/Desktop/plant-care-bot/mac_backup"
mkdir -p "$TARGET_DIR/photos"

# Забираем новые и изменённые фото без удаления уже скачанных локально
rclone copy gdrive:plant-bot-data/photos "$TARGET_DIR/photos" --update

# Забираем актуальную базу фото-архива
rclone copyto gdrive:plant-bot-data/photo_archive.db "$TARGET_DIR/photo_archive.db" --update
