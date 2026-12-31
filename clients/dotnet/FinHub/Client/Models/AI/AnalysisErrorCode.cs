using System.Text.Json.Serialization;

namespace FinHub.Client.Models.AI;

[JsonConverter(typeof(JsonStringEnumConverter<AnalysisErrorCode>))]
public enum AnalysisErrorCode
{
    Timeout,
    RateLimited,
    VerificationUnavailable,
    AnalysisUnavailable,
}
