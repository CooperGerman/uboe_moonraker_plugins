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

EXCLUDE_FILE="${HOME}/moonraker/.git/info/exclude"

# Remove a previously linked component that has since been renamed or removed
# from this repository, so stale symlinks, bytecode and git excludes do not linger.
remove_stale_component() {
	local base="$1"
	if [ ! -f "${SCRIPT_DIR}/${base}" ]; then
		if [ -L "${MOONRAKER_DIR}/components/${base}" ]; then
			rm -f "${MOONRAKER_DIR}/components/${base}"
			echo "Removed stale link: ${base}"
		fi
		rm -f "${MOONRAKER_DIR}/components/__pycache__/${base%.py}."*.pyc
		local exclude_entry="moonraker/components/${base}"
		if [ -f "${EXCLUDE_FILE}" ] && grep -qF "${exclude_entry}" "${EXCLUDE_FILE}"; then
			grep -vxF "${exclude_entry}" "${EXCLUDE_FILE}" > "${EXCLUDE_FILE}.tmp" || true
			mv "${EXCLUDE_FILE}.tmp" "${EXCLUDE_FILE}"
			echo "Removed stale git exclude: ${exclude_entry}"
		fi
	fi
}

remove_stale_component "uboe_has_updates.py"

echo "Linking .py files from ${SCRIPT_DIR} to ${MOONRAKER_DIR}/components"

# Find and symlink all .py files in the script directory (not subdirectories)
for f in "${SCRIPT_DIR}"/*.py ; do
	if [ -f "$f" ]; then
		base=$(basename "$f")
		rm -f "${MOONRAKER_DIR}/components/${base}"
		ln -sf "${SCRIPT_DIR}/${base}" "${MOONRAKER_DIR}/components/${base}"
        cache_pattern="${MOONRAKER_DIR}/components/__pycache__/${base%.py}."*.pyc
        for cached_file in ${cache_pattern}; do
            if [ -f "$cached_file" ]; then
                rm -f "$cached_file"
            fi
        done
		echo "Linked: ${base}"
		# Add the symlinked file to git's local exclude list to avoid it showing as untracked
		exclude_entry="moonraker/components/${base}"
		if ! grep -qF "${exclude_entry}" "${EXCLUDE_FILE}"; then
			echo "${exclude_entry}" >> "${EXCLUDE_FILE}"
			echo "Added to git exclude: ${exclude_entry}"
		fi
	fi
done

# Link the shared uboe_libs package (as a whole folder) so plugins can
# import helpers via `from ..uboe_libs.<module> import ...`.
if [ -d "${SCRIPT_DIR}/uboe_libs" ]; then
	rm -rf "${MOONRAKER_DIR}/components/uboe_libs"
	ln -sfn "${SCRIPT_DIR}/uboe_libs" "${MOONRAKER_DIR}/components/uboe_libs"
	echo "Linked: uboe_libs/"
	rm -rf "${MOONRAKER_DIR}/components/__pycache__/uboe_libs."*
	exclude_entry="moonraker/components/uboe_libs"
	if ! grep -qF "${exclude_entry}" "${HOME}/moonraker/.git/info/exclude"; then
		echo "${exclude_entry}" >> "${HOME}/moonraker/.git/info/exclude"
		echo "Added to git exclude: ${exclude_entry}"
	fi
fi

# Resolve the VAOC Klipper config directory:
#   1. UBOE_VAOC_CFG_DIR environment variable
#   2. ~/.config/uboe-moonraker-plugins/vaoc-config-path (first line)
#   3. Default: ${HOME}/printer_data/config
UBOE_CFG_PATH_FILE="${HOME}/.config/uboe-moonraker-plugins/vaoc-config-path"
VAOC_CFG_DIR="${UBOE_VAOC_CFG_DIR:-}"
if [ -z "${VAOC_CFG_DIR}" ] && [ -f "${UBOE_CFG_PATH_FILE}" ]; then
    # The file may hold a directory or the full path to uboe_vaoc.cfg.
    VAOC_CFG_DIR="$(head -n 1 "${UBOE_CFG_PATH_FILE}" | tr -d '[:space:]')"
    case "${VAOC_CFG_DIR}" in
        *.cfg) VAOC_CFG_DIR="$(dirname "${VAOC_CFG_DIR}")" ;;
    esac
    echo "Using VAOC config directory from ${UBOE_CFG_PATH_FILE}: ${VAOC_CFG_DIR}"
fi
VAOC_CFG_DIR="${VAOC_CFG_DIR:-${HOME}/printer_data/config}"

# Link VAOC Klipper macros at the resolved destination.
# Regular files are preserved only when they differ from the repository source.
if [ -f "${SCRIPT_DIR}/config/uboe_vaoc.cfg" ]; then
    VAOC_CFG_PATH="${VAOC_CFG_DIR}/uboe_vaoc.cfg"
    mkdir -p "${VAOC_CFG_DIR}"
    if [ -L "${VAOC_CFG_PATH}" ]; then
        ln -sfn "${SCRIPT_DIR}/config/uboe_vaoc.cfg" "${VAOC_CFG_PATH}"
        echo "Linked VAOC Klipper config: ${VAOC_CFG_PATH}"
    elif [ -e "${VAOC_CFG_PATH}" ]; then
        if cmp -s "${SCRIPT_DIR}/config/uboe_vaoc.cfg" "${VAOC_CFG_PATH}"; then
            rm -f "${VAOC_CFG_PATH}"
            ln -s "${SCRIPT_DIR}/config/uboe_vaoc.cfg" "${VAOC_CFG_PATH}"
            echo "Migrated unchanged Klipper config to symlink: ${VAOC_CFG_PATH}"
        else
            echo "Preserved customized Klipper config: ${VAOC_CFG_PATH}"
        fi
    else
        ln -s "${SCRIPT_DIR}/config/uboe_vaoc.cfg" "${VAOC_CFG_PATH}"
        echo "Linked VAOC Klipper config: ${VAOC_CFG_PATH}"
    fi
fi

# Create/refresh the dedicated VAOC vision venv used by `vision_python`
# (holds OpenCV/numpy for tools/vaoc_vision.py, isolated from Moonraker's venv).
VAOC_VISION_ENV="${UBOE_VAOC_VISION_ENV:-${HOME}/vaoc-vision-env}"
if [ ! -x "${VAOC_VISION_ENV}/bin/python" ]; then
    python3 -m venv "${VAOC_VISION_ENV}"
    echo "Created venv: ${VAOC_VISION_ENV}"
fi
if [ -f "${SCRIPT_DIR}/requirements-vision.txt" ]; then
    "${VAOC_VISION_ENV}/bin/pip" install -r "${SCRIPT_DIR}/requirements-vision.txt"
fi

# activate moonraker venv and install requirements.txt
if [ -f "${SCRIPT_DIR}/requirements.txt" ]; then
    "${HOME}/moonraker-env/bin/pip" install -r "${SCRIPT_DIR}/requirements.txt"
fi


echo "Installation complete!"
