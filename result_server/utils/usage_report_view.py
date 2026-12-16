from utils.evidence_snapshot import build_evidence_snapshot
from utils.node_hours import aggregate_node_hours
from utils.performance_telemetry import build_performance_telemetry
from utils.profile_usage_overview import build_profile_usage_overview
from utils.usage_query_params import parse_usage_query_params, select_usage_periods


def build_usage_report_context(
    received_dir,
    args,
    current_fiscal_year,
    db_path=None,
    estimated_dir=None,
    benchkit_commit="",
    *, report=None, selection=None, record_source=None,
):
    """Build the Usage report view-model from request args and collected results."""
    params = parse_usage_query_params(args, current_fiscal_year)
    period_type = params["period_type"]
    fiscal_year = params["fiscal_year"]
    period_filter = params["period_filter"]

    context = {
        "period_type": period_type,
        "fiscal_year": fiscal_year,
        "period_filter": period_filter,
    }
    kwargs = {'selection': selection} if selection is not None else {}
    if record_source is not None:
        kwargs['record_source'] = record_source
    if report in (None, 'node_hours'):
        result = aggregate_node_hours(received_dir, fiscal_year, period_type, **kwargs)
        period_filter, filtered_periods = select_usage_periods(result['periods'], period_filter)
        context.update(result=result, period_filter=period_filter, filtered_periods=filtered_periods)
    if report in (None, 'profiles'):
        context['profile_usage_overview'] = build_profile_usage_overview(received_dir, db_path, **kwargs)
    if report in (None, 'performance'):
        context['performance_telemetry'] = build_performance_telemetry(received_dir, estimated_dir or received_dir, **kwargs)
    if report in (None, 'evidence'):
        context['evidence_snapshot'] = build_evidence_snapshot(
            received_dir, estimated_dir or received_dir, benchkit_commit=benchkit_commit, **kwargs)
    return context
