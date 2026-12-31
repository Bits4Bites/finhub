using System.Text.Json.Serialization;

namespace FinHub.Client.Models.AI;

/// <summary>Caller-facing reason why no usable analysis is available.</summary>
public sealed record AnalysisError
{
    [JsonPropertyName("code")]
    public required AnalysisErrorCode Code { get; init; }

    [JsonPropertyName("message")]
    public required string Message { get; init; }
}
