"""
Board definitions for updater.py.

One entry per board. To add a board, copy an entry and adjust it. Fields:

  id           preset name used with --board. Must be unique per coprocessor
               (the same id may exist for both the C5 and the C6).
  coprocessor  "esp32c5" or "esp32c6".
  name         description shown in the wizard and by --list-boards.
  sdkconfig    sdkconfig lines for the P4 updater build that select the
               board's SDIO wiring (one of ESP-Hosted's built-in pinouts).
  cp_layout    optional. Only for boards whose coprocessor, as delivered, does
               not use the default partition layout (table at 0x8000): the
               prebuilt esphome images bootloop on them, so versions of the
               other ESP-Hosted generation are built locally (see cpbuild.py)
               for the board's own table. Keys:
                 name    short id, used for the local build directory
                 csv     coprocessor partition CSV, relative to this folder
                 offset  partition table offset on the coprocessor
                 gen     ESP-Hosted major version (2 or 3) the board shipped
                         with; its prebuilt images fit the layout, versions of
                         the other generation are built locally
                 label   description shown when the layout is used
"""

BOARDS = [
    # ---------------------------------------------------------------- ESP32-C6
    {
        "id": "function-ev",
        "coprocessor": "esp32c6",
        "name": "ESP32-P4-Function-EV-Board (C6)",
        "sdkconfig": ["CONFIG_ESP_HOSTED_P4_DEV_BOARD_FUNC_BOARD=y"],
    },
    {
        "id": "p4-c6-core",
        "coprocessor": "esp32c6",
        "name": "ESP32-P4 + C6 Core Board",
        "sdkconfig": ["CONFIG_ESP_HOSTED_P4_C6_CORE_BOARD=y"],
    },
    {
        "id": "p4-eye",
        "coprocessor": "esp32c6",
        "name": "ESP32-P4-EYE",
        "sdkconfig": ["CONFIG_ESP32P4_EYE_C6_BOARD=y"],
    },
    {
        "id": "m5-tab5",
        "coprocessor": "esp32c6",
        "name": "M5Stack Tab5",
        "sdkconfig": ["CONFIG_ESP32P4_TAB5_C6_BOARD=y"],
    },
    {
        "id": "waveshare-nano",
        "coprocessor": "esp32c6",
        "name": "Waveshare ESP32-P4-NANO (on-board C6)",
        "sdkconfig": ["CONFIG_ESP_HOSTED_P4X_C5_DEV_BOARD_FUNC_BOARD=y"],
    },

    # ---------------------------------------------------------------- ESP32-C5
    {
        "id": "p4x-function-ev",
        "coprocessor": "esp32c5",
        "name": "ESP32-P4X-Function-EV-Board (on-board C5)",
        "sdkconfig": ["CONFIG_ESP_HOSTED_P4X_C5_DEV_BOARD_FUNC_BOARD=y"],
    },
    {
        "id": "waveshare-nano-wifi6-db",
        "coprocessor": "esp32c5",
        "name": "Waveshare ESP32-P4-NANO-WIFI6-DB (on-board C5)",
        "sdkconfig": ["CONFIG_ESP_HOSTED_P4X_C5_DEV_BOARD_FUNC_BOARD=y"],
        "cp_layout": {
            "name": "waveshare-p4-nano-wifi6-db",
            "csv": "coprocessor/partitions/waveshare_p4_nano_wifi6_c5.csv",
            "offset": "0xC000",
            # Identical to the stock ESP-Hosted 2.x C5 table: the prebuilt 2.x
            # images fit it, only 3.x needs a local build.
            "gen": 2,
            "label": "Waveshare ESP32-P4-NANO-WIFI6-DB layout (stock 2.x C5, table at 0xC000)",
        },
    },
    {
        "id": "function-ev",
        "coprocessor": "esp32c5",
        "name": "ESP32-P4-Function-EV-Board with C5 module",
        "sdkconfig": ["CONFIG_ESP_HOSTED_P4_DEV_BOARD_FUNC_BOARD=y"],
    },
    {
        "id": "p4-c5-core",
        "coprocessor": "esp32c5",
        "name": "ESP32-P4 + C5 Core Board",
        "sdkconfig": ["CONFIG_ESP_HOSTED_P4_C5_CORE_BOARD=y"],
    },
]
