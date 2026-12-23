EXTENSION = sensor_compress
MODULE_big = sensor_compress
OBJS = $(patsubst %.c,%.o,$(wildcard src/*.c))
DATA = $(wildcard src/$(EXTENSION)--*.sql)

REGRESS = sensor_compress install legacy_codec mqtt archive archive_stats archive_pruning archive_columns \
          archive_filters archive_performance archive_on_demand archive_text archive_resources \
          archive_admission archive_window archive_encoding archive_adaptive archive_groups archive_topn archive_features
SHLIB_LINK += -lzstd -lm
PG_CONFIG ?= pg_config
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)
