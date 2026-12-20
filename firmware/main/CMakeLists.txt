idf_component_register(
    SRCS "app_main.cc" "fridge_app.cc" "net.cc" "display.cc" "voice.cc" "keys.cc" "zectrix_canvas.cc"
         "store.cc" "cjk.cc" "cloud.cc" "offline.cc"
         "blobstore.cc" "timekeeper.cc" "ota.cc" "provision.cc" "pair.cc"
    INCLUDE_DIRS "."
    REQUIRES
        zectrix_board
        zectrix_epd
        esp_wifi
        esp_netif
        esp_event
        esp_http_client
        esp_http_server
        esp_timer
        esp_driver_gpio
        esp_driver_usb_serial_jtag
        nvs_flash
        json
        esp_partition
        esp_rom
        app_update
        esp_app_format
        mbedtls
)

target_compile_features(${COMPONENT_LIB} PUBLIC cxx_std_17)

# 通用固件（工作版设备）：idf.py -B build-generic -DNOTE4_GENERIC=1 build
if(NOTE4_GENERIC)
    target_compile_definitions(${COMPONENT_LIB} PRIVATE NOTE4_GENERIC=1)
endif()
