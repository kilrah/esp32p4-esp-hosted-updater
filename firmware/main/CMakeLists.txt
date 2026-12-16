idf_component_register(SRCS "main.c"
                       INCLUDE_DIRS "."
                       REQUIRES esp_hosted
                       PRIV_REQUIRES esp_partition esp_system esp_event mbedtls)
