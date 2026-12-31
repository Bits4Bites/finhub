using System.Text.Json.Serialization;
using FinHub.Client.Models.AI;

namespace FinHub.Client.Models.Portfolios;

/// <summary>
/// Failed Review with safe error details, optional known metadata, and no financial advice.
/// </summary>
public sealed record PortfolioReviewFailure : IPortfolioAnalysisResult
{
    [JsonPropertyName("result_type")]
    public string ResultType { get; init; } = "PortfolioReview";

    [JsonPropertyName("as_of")]
    public required DateTimeOffset AsOf { get; init; }

    [JsonPropertyName("review_status")]
    public string ReviewStatus { get; init; } = "Failed";

    [JsonPropertyName("error")]
    public required AnalysisError Error { get; init; }

    [JsonPropertyName("strategy")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public PortfolioReviewStrategy? Strategy { get; init; }

    [JsonPropertyName("country")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public string? Country { get; init; }

    [JsonPropertyName("investor_theme")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public string? InvestorTheme { get; init; }

    [JsonPropertyName("snapshot")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public PortfolioReviewSnapshot? Snapshot { get; init; }

    [JsonPropertyName("budget")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public PortfolioBudget? Budget { get; init; }

    [JsonPropertyName("summary")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public string? Summary { get; init; }

    [JsonPropertyName("strengths")]
    public IReadOnlyList<PortfolioReviewStrength> Strengths { get; init; } = [];

    [JsonPropertyName("risks")]
    public IReadOnlyList<PortfolioReviewRisk> Risks { get; init; } = [];

    [JsonPropertyName("holding_reviews")]
    public IReadOnlyList<PortfolioHoldingReview> HoldingReviews { get; init; } = [];

    [JsonPropertyName("target_portfolio")]
    public IReadOnlyList<PortfolioReviewTargetPosition> TargetPortfolio { get; init; } = [];

    [JsonPropertyName("target_turnover")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public double? TargetTurnover { get; init; }

    [JsonPropertyName("rebalance_requested")]
    public required bool RebalanceRequested { get; init; }

    [JsonPropertyName("rebalance_recommended")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public PortfolioReviewRebalanceFlag? RebalanceRecommended { get; init; }

    [JsonPropertyName("major_rebalance_reasons")]
    public IReadOnlyList<string> MajorRebalanceReasons { get; init; } = [];

    [JsonPropertyName("action_plan")]
    public PortfolioReviewActionPlan? ActionPlan { get; init; }

    [JsonPropertyName("overall_data_quality")]
    public DataQuality OverallDataQuality { get; init; } = DataQuality.Insufficient;

    [JsonPropertyName("data_gaps")]
    public IReadOnlyList<string> DataGaps { get; init; } = [];

    [JsonPropertyName("validation_warnings")]
    public IReadOnlyList<string> ValidationWarnings { get; init; } = [];

    [JsonPropertyName("references")]
    public IReadOnlyList<ReferenceSource> References { get; init; } = [];
}
