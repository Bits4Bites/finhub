using System.Text.Json;
using FinHub.Client.Models.AI;
using FinHub.Client.Models.Portfolios;
using FinHub.Client.Schemas;
using FinHub.Client.Schemas.PortfolioAnalysis;
using MyPo.Shared.Api;
using Xunit;

namespace FinHub.Client.Contracts.Tests;

public sealed class PortfolioReviewFailureTests
{
    private const string FailureData =
        """
        {
          "result_type": "PortfolioReview",
          "as_of": "2026-12-30T04:42:42+00:00",
          "review_status": "Failed",
          "error": {
            "code": "Timeout",
            "message": "No usable review is available. Please retry later."
          },
          "country": "US",
          "strategy": "LongTerm",
          "investor_theme": "Long-term growth.",
          "strengths": [],
          "risks": [],
          "holding_reviews": [],
          "target_portfolio": [],
          "rebalance_requested": true,
          "major_rebalance_reasons": [],
          "action_plan": null,
          "overall_data_quality": "Insufficient",
          "data_gaps": [],
          "validation_warnings": [],
          "references": []
        }
        """;

    [Fact]
    public void Failed_review_dispatches_without_requiring_successful_financial_data()
    {
        var json = $$"""
            {"status":502,"message":"Review unavailable","data":{{FailureData}}}
            """;
        var response = JsonSerializer.Deserialize<AnalyzePortfolioResponse>(json);

        Assert.NotNull(response);
        Assert.Equal(502, response.Status);
        var failure = Assert.IsType<PortfolioReviewFailure>(response.Data);
        Assert.Equal("Failed", failure.ReviewStatus);
        Assert.Equal(AnalysisErrorCode.Timeout, failure.Error.Code);
        Assert.Equal(DataQuality.Insufficient, failure.OverallDataQuality);
        Assert.Equal("US", failure.Country);
        Assert.Equal(PortfolioReviewStrategy.LongTerm, failure.Strategy);
        Assert.Null(failure.Snapshot);
        Assert.Null(failure.Budget);
        Assert.Null(failure.TargetTurnover);
        Assert.Null(failure.RebalanceRecommended);
        Assert.Null(failure.ActionPlan);
        Assert.Empty(failure.TargetPortfolio);

        using var document = JsonDocument.Parse(JsonSerializer.Serialize(response));
        var data = document.RootElement.GetProperty("data");
        Assert.Equal("PortfolioReview", data.GetProperty("result_type").GetString());
        Assert.Equal("Failed", data.GetProperty("review_status").GetString());
        Assert.False(data.TryGetProperty("target_turnover", out _));
        Assert.False(data.TryGetProperty("rebalance_recommended", out _));
        Assert.Equal(JsonValueKind.Null, data.GetProperty("action_plan").ValueKind);
    }

    [Fact]
    public void Typed_failure_envelope_preserves_the_diagnostic_payload()
    {
        var json = $$"""
            {"status":502,"message":"Review unavailable","data":{{FailureData}}}
            """;
        var response = JsonSerializer.Deserialize<AnalyzePortfolioReviewFailureResponse>(json);

        Assert.NotNull(response);
        Assert.NotNull(response.Data);
        Assert.Equal(AnalysisErrorCode.Timeout, response.Data.Error.Code);
        Assert.Equal("Long-term growth.", response.Data.InvestorTheme);
        Assert.True(response.Data.RebalanceRequested);
    }

    [Fact]
    public void Async_failed_review_preserves_failed_state_and_analysis_data()
    {
        var json = $$"""
            {
              "status":502,
              "message":"Review unavailable",
              "data":{{FailureData}},
              "extra":{"task_id":"review-task","state":"FAILED"}
            }
            """;
        var response = JsonSerializer.Deserialize<AnalyzePortfolioAsyncResponse>(json);

        Assert.NotNull(response);
        Assert.Equal(502, response.Status);
        Assert.Equal(TaskState.Failed, response.Extra.State);
        var failure = Assert.IsType<PortfolioReviewFailure>(response.Data);
        Assert.Equal(AnalysisErrorCode.Timeout, failure.Error.Code);
        Assert.Empty(failure.References);

        using var document = JsonDocument.Parse(JsonSerializer.Serialize(response));
        Assert.Equal(
            "FAILED",
            document.RootElement.GetProperty("extra").GetProperty("state").GetString()
        );
        Assert.Equal(
            "Failed",
            document.RootElement.GetProperty("data").GetProperty("review_status").GetString()
        );
    }
}
