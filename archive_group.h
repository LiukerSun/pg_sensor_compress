#ifndef SC_ARCHIVE_GROUP_H
#define SC_ARCHIVE_GROUP_H

#include "postgres.h"
#include "funcapi.h"

/* Pairs of (operation, 1-based source attribute). No executable addresses,
 * function OIDs or trusted offsets are passed through the SQL interface. */
typedef enum
{
    SG_KEY = 1, SG_MINUTE, SG_REGEX, SG_DISTINCT,
    SG_COUNT, SG_NONNULL, SG_SUM, SG_LENGTH, SG_MIN
} ScGroupOp;

#define SG_MAX_KEYS 4
#define SG_MAX_FIELDS 12

typedef struct ScGroup ScGroup;

extern bool sc_enable_groups;
extern void sc_init_groups(void);
extern ScGroup *sc_group_prepare(FunctionCallInfo fcinfo, TupleDesc source,
                                 ReturnSetInfo *rs, bytea *mask);
extern void sc_group_bind(ScGroup *g, int att, Datum *values, bool *nulls);
extern int sc_group_run(ScGroup *g, int n);
extern bool sc_group_legacy(ScGroup *g, Datum *values, bool *nulls);
extern void sc_group_metrics(StringInfo json, bool reset);
extern Datum sc_archive_length(PG_FUNCTION_ARGS);
extern Datum sc_archive_regexp_replace(PG_FUNCTION_ARGS);
#endif
