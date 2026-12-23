EXTENSION = sensor_compress
MODULE_big = sensor_compress
OBJS = sensor_compress.o indexed.o mqtt.o archive_stats.o archive_columns.o archive_group.o archive_topn.o
DATA = sensor_compress--1.0.sql sensor_compress--1.0--1.1.sql sensor_compress--1.1--1.2.sql \
       sensor_compress--1.2--1.3.sql sensor_compress--1.3--1.4.sql sensor_compress--1.4--1.5.sql \
       sensor_compress--1.5--1.6.sql sensor_compress--1.6--1.6.1.sql sensor_compress--1.6.1--1.7.0.sql \
       sensor_compress--1.7.0--1.8.0.sql sensor_compress--1.8.0--1.8.1.sql sensor_compress--1.8.1--1.8.2.sql \
       sensor_compress--1.8.2--1.8.3.sql sensor_compress--1.8.3--1.8.4.sql sensor_compress--1.8.4--1.8.5.sql \
       sensor_compress--1.8.5--1.8.6.sql sensor_compress--1.8.6--1.8.7.sql \
       sensor_compress--1.8.7--1.8.8.sql sensor_compress--1.8.8--1.8.9.sql \
       sensor_compress--1.8.9--1.8.10.sql
REGRESS = sensor_compress upgrade mqtt archive archive_stats archive_pruning archive_columns \
          archive_filters archive_performance archive_on_demand archive_text archive_resources \
          archive_admission archive_window archive_encoding archive_adaptive archive_groups archive_topn
SHLIB_LINK += -lzstd -lm
PG_CONFIG ?= pg_config
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)
