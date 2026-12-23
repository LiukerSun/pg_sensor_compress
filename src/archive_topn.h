#ifndef SC_ARCHIVE_TOPN_H
#define SC_ARCHIVE_TOPN_H

#include "postgres.h"
#include "optimizer/planner.h"

extern void sc_init_topn(void);
extern int sc_topn_limit(Query *query);
extern PlannedStmt *sc_plan_topn(planner_hook_type planner, Query *query, const char *text,
                                 int options, ParamListInfo params, int limit);
extern void sc_topn_metrics(StringInfo json, bool reset);
#endif
