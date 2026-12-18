EXTENSION = sensor_compress
MODULE_big = sensor_compress
OBJS = sensor_compress.o indexed.o mqtt.o
DATA = sensor_compress--1.0.sql sensor_compress--1.0--1.1.sql sensor_compress--1.1--1.2.sql
REGRESS = sensor_compress upgrade mqtt
SHLIB_LINK += -lzstd -lm
PG_CONFIG ?= pg_config
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)
