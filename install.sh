#!/bin/bash
###############################################################################
##
## 88        88 88
## 88        88 88
## 88        88 88
## 88        88 88,dPPYba,   ,adPPYba,   ,adPPYba,
## 88        88 88P'    "8a a8"     "8a a8P_____88
## 88        88 88       d8 8b       d8 8PP"""""""
## Y8a.    .a8P 88b,   ,a8" "8a,   ,a8" "8b,   ,aa
##  `"Y8888Y"'  `"8Ybbd8"'   `"YbbdP"'   `"Ybbd8"'
##
###############################################################################
## © Copyright 2023 Uboe S.A.S
## File:        install.sh
## Author(s):   Y.L.P.
## Description: Installation script to symlink Python files to Moonraker components
###############################################################################

set -e

MOONRAKER_DIR="${HOME}/moonraker/moonraker"
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
VAOC_PATH_CONFIG="${HOME}/.config/uboe-moonraker-plugins/vaoc-config-path"
VAOC_CONFIG_PATH="${HOME}/printer_data/config/uboe_vaoc.cfg"
if [ ! -f "${SCRIPT_DIR}/config/uboe_vaoc.cfg" ]; then
	echo "Error: VAOC config template is missing from ${SCRIPT_DIR}/config" >&2
	exit 1
fi
if [ -f "${VAOC_PATH_CONFIG}" ]; then
	mapfile -t vaoc_paths < "${VAOC_PATH_CONFIG}"
	if [ "${#vaoc_paths[@]}" -ne 1 ] || [[ "${vaoc_paths[0]}" != /* ]]; then
		echo "Error: ${VAOC_PATH_CONFIG} must contain one absolute destination path" >&2
		exit 1
	fi
	VAOC_CONFIG_PATH="${vaoc_paths[0]}"
fi
if [ ! -d "$(dirname "${VAOC_CONFIG_PATH}")" ]; then
	echo "Error: VAOC config destination directory does not exist: $(dirname "${VAOC_CONFIG_PATH}")" >&2
	exit 1
fi

echo "Linking .py files from ${SCRIPT_DIR} to ${MOONRAKER_DIR}/components"

# Find and symlink all .py files in the script directory (not subdirectories)
for f in "${SCRIPT_DIR}"/*.py ; do
	if [ -f "$f" ]; then
		base=$(basename "$f")
		rm -f "${MOONRAKER_DIR}/components/${base}"
		ln -sf "${SCRIPT_DIR}/${base}" "${MOONRAKER_DIR}/components/${base}"
		echo "Linked: ${base}"
		# Add the symlinked file to git's local exclude list to avoid it showing as untracked
		exclude_entry="moonraker/components/${base}"
		if ! grep -qF "${exclude_entry}" "${HOME}/moonraker/.git/info/exclude"; then
			echo "${exclude_entry}" >> "${HOME}/moonraker/.git/info/exclude"
			echo "Added to git exclude: ${exclude_entry}"
		fi
	fi
done

if [ -e "${VAOC_CONFIG_PATH}" ] || [ -L "${VAOC_CONFIG_PATH}" ]; then
	if [ -L "${VAOC_CONFIG_PATH}" ] && [ "$(readlink -f "${VAOC_CONFIG_PATH}")" = "$(readlink -f "${SCRIPT_DIR}/config/uboe_vaoc.cfg")" ]; then
		echo "VAOC config already linked: ${VAOC_CONFIG_PATH}"
	else
		echo "Warning: preserving existing VAOC config at ${VAOC_CONFIG_PATH}; check it manually for updates" >&2
	fi
else
	ln -s "${SCRIPT_DIR}/config/uboe_vaoc.cfg" "${VAOC_CONFIG_PATH}"
	echo "Linked VAOC config: ${VAOC_CONFIG_PATH}"
fi
echo "Add the VAOC config include to Klipper manually if needed."

# activate moonraker venv and install requirements.txt
if [ -f "${SCRIPT_DIR}/requirements.txt" ]; then
    "${HOME}/moonraker-env/bin/pip" install -r "${SCRIPT_DIR}/requirements.txt"
fi


echo "Installation complete!"
