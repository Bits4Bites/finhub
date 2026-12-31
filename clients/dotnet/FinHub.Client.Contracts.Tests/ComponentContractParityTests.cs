using System.Reflection;
using System.Text.Json;
using System.Text.Json.Serialization;
using FinHub.Client.Models.Markets;
using FinHub.Client.Models.Portfolios;
using FinHub.Client.Schemas.MarketIndex;
using MyPo.Shared.Api;
using Xunit;
using Xunit.Abstractions;

namespace FinHub.Client.Contracts.Tests;

public sealed class ComponentContractParityTests
{
    private static readonly NullabilityInfoContext Nullability = new();

    private static readonly IReadOnlyDictionary<
        string,
        (bool DotNetNullable, bool OpenApiNullable)
    > KnownNullabilityMismatches =
        new Dictionary<string, (bool DotNetNullable, bool OpenApiNullable)>(
            StringComparer.Ordinal
        )
        {
            ["ListingEvent.exchange"] = (true, false),
            ["ListingEvent.company_name"] = (true, false),
            ["UpcomingDividendEvent.exchange"] = (true, false),
            ["UpcomingDividendEvent.company_name"] = (true, false),
            ["UpcomingEarningsEvent.exchange"] = (true, false),
            ["UpcomingEarningsEvent.company_name"] = (true, false),
            ["DividendEventMetrics.exchange"] = (true, false),
            ["DividendEventMetrics.company_name"] = (true, false),
            // Failed reviews use a separate DTO without changing existing success getters.
            ["PortfolioReview.strategy"] = (false, true),
            ["PortfolioReview.country"] = (false, true),
            ["PortfolioReview.investor_theme"] = (false, true),
            ["PortfolioReview.snapshot"] = (false, true),
            ["PortfolioReview.budget"] = (false, true),
            ["PortfolioReview.summary"] = (false, true),
            ["PortfolioReview.target_turnover"] = (false, true),
            ["PortfolioReview.rebalance_recommended"] = (false, true),
        };

    private static readonly IReadOnlyList<string> AnalyzeTickerRootComponents =
    [
        "AnalyzeTickerRequest",
        "AnalyzeTickerResponse",
        "AnalyzeTickerAsyncResponse",
        "BaseResponse",
    ];

    private static readonly IReadOnlySet<string> AnalyzeTickerDecimalComponents =
        new HashSet<string>(StringComparer.Ordinal)
        {
            "TickerHoldingInput",
            "TickerHoldingSnapshot",
            "TickerMarketSnapshot",
            "TickerPriceForecast",
            "TickerPriceRange",
        };

    private static readonly IReadOnlySet<string> UnformattedInt64Properties =
        new HashSet<string>(StringComparer.Ordinal)
        {
            "CompanyBriefInfo.market_cap",
            "DividendEventMetrics.avg_dvt_7d",
            "DividendEventMetrics.avg_volume_30d",
            "DividendEventMetrics.std_dvt_7d",
            "DividendEventMetrics.std_volume_30d",
            "DividendEventMetrics.timestamp",
            "HistoryPoint.timestamp",
            "HistoryPoint.volume",
            "ListingEvent.capital_to_raise",
            "ListingEvent.timestamp",
            "StockHistory.average_volume_30d",
            "StockHistory.current_volume",
            "StockHistory.yesterday_volume",
            "StockQuote.ask_size",
            "StockQuote.bid_size",
            "StockQuote.market_cap",
            "StockQuote.market_volume",
            "SymbolDividend.ex_dividend_date",
            "SymbolDividend.last_dividend_date",
            "SymbolInfo.ebitda",
            "SymbolInfo.market_cap",
            "SymbolInfo.total_cash",
            "SymbolInfo.total_debt",
            "SymbolInfo.total_revenue",
            "SymbolOverview.ebitda",
            "SymbolOverview.market_cap",
            "SymbolOverview.total_cash",
            "SymbolOverview.total_debt",
            "SymbolOverview.total_revenue",
            "TickerMarketSnapshot.market_cap",
            "TickerMarketSnapshot.market_volume",
            "UpcomingDividendEvent.timestamp",
            "UpcomingEarningsEvent.market_cap",
            "UpcomingEarningsEvent.revenue",
            "UpcomingEarningsEvent.revenue_forecast",
            "UpcomingEarningsEvent.timestamp",
        };

    private readonly ITestOutputHelper _output;

    public ComponentContractParityTests(ITestOutputHelper output)
    {
        _output = output;
    }

    [Fact]
    public void Every_client_component_has_an_unambiguous_dotnet_type()
    {
        var errors = new List<string>();
        var mappedTypes = new HashSet<Type>();

        foreach (var component in OpenApiContract.Schemas.EnumerateObject())
        {
            if (ContractMappings.IgnoredOpenApiComponents.Contains(component.Name))
            {
                continue;
            }

            if (
                !ContractMappings.TryResolveComponentType(
                    component.Name,
                    out var contractType
                )
            )
            {
                errors.Add(
                    $"OpenAPI component '{component.Name}' has no unambiguous .NET type."
                );
                continue;
            }

            mappedTypes.Add(contractType!);
        }

        var intentionalNonComponentTypes = new HashSet<Type>
        {
            typeof(GetMarketIndexResponse),
            typeof(MarketIndexConstituent),
            typeof(ApiResp),
            typeof(ApiResp<>),
            typeof(AsyncApiResponse<>),
        };
        var uncoveredTypes = ContractMappings
            .ContractsAssembly.GetExportedTypes()
            .Where(
                type =>
                    type.IsClass
                    && !type.IsAbstract
                    && !type.Name.EndsWith("JsonConverter", StringComparison.Ordinal)
            )
            .Where(type => !mappedTypes.Contains(type))
            .Where(type => !intentionalNonComponentTypes.Contains(type))
            .OrderBy(type => type.FullName, StringComparer.Ordinal)
            .ToArray();

        foreach (var type in uncoveredTypes)
        {
            errors.Add(
                $".NET contract '{type.FullName}' is not covered by an OpenAPI component mapping."
            );
        }

        AssertNoErrors("Component coverage failures", errors);
    }

    [Fact]
    public void Object_properties_match_names_nullability_and_types()
    {
        var errors = new List<string>();
        var warnings = new List<string>();
        var observedKnownNullabilityMismatches = new HashSet<string>(
            StringComparer.Ordinal
        );

        foreach (var component in OpenApiContract.Schemas.EnumerateObject())
        {
            if (ContractMappings.IgnoredOpenApiComponents.Contains(component.Name))
            {
                continue;
            }

            var contractType = ContractMappings.ResolveComponentType(component.Name);
            CompareObjectComponent(
                component.Name,
                component.Value,
                contractType,
                errors,
                warnings: warnings,
                observedKnownNullabilityMismatches:
                    observedKnownNullabilityMismatches
            );
        }

        foreach (
            var staleWarning in KnownNullabilityMismatches.Keys.Except(
                observedKnownNullabilityMismatches,
                StringComparer.Ordinal
            )
        )
        {
            errors.Add(
                $"{staleWarning}: configured nullability warning is no longer observed."
            );
        }

        foreach (var warning in warnings.Order(StringComparer.Ordinal))
        {
            _output.WriteLine($"WARNING: {warning}");
        }

        AssertNoErrors("OpenAPI object parity failures", errors);
    }

    [Fact]
    public void Analyze_ticker_transitive_components_match_OpenAPI()
    {
        var errors = new List<string>();

        foreach (
            var componentName in GetTransitiveComponents(
                AnalyzeTickerRootComponents
            ).Order(StringComparer.Ordinal)
        )
        {
            CompareObjectComponent(
                componentName,
                OpenApiContract.GetSchema(componentName),
                ContractMappings.ResolveComponentType(componentName),
                errors,
                requireAnalyzeTickerDecimals: true
            );
        }

        AssertNoErrors("Analyze Ticker OpenAPI parity failures", errors);
    }

    [Fact]
    public void Enum_converters_round_trip_every_exact_OpenAPI_wire_value()
    {
        var errors = new List<string>();
        var enumCases = new Dictionary<Type, (HashSet<string> Values, List<string> Paths)>();

        foreach (var component in OpenApiContract.Schemas.EnumerateObject())
        {
            if (ContractMappings.IgnoredOpenApiComponents.Contains(component.Name))
            {
                continue;
            }

            var contractType = ContractMappings.ResolveComponentType(component.Name);
            var properties = GetPropertiesByJsonName(contractType, errors);
            foreach (var propertySchema in component.Value.GetProperty("properties").EnumerateObject())
            {
                var expectedValues = OpenApiContract.GetEnumStrings(propertySchema.Value);
                if (expectedValues.Count == 0)
                {
                    continue;
                }

                var path = $"{component.Name}.{propertySchema.Name}";
                if (!properties.TryGetValue(propertySchema.Name, out var property))
                {
                    errors.Add($"{path}: no matching .NET property exists.");
                    continue;
                }

                var enumType = Nullable.GetUnderlyingType(property.PropertyType)
                    ?? property.PropertyType;
                if (!enumType.IsEnum)
                {
                    errors.Add(
                        $"{path}: OpenAPI declares enum values, but .NET type is "
                            + $"'{FormatType(enumType)}'."
                    );
                    continue;
                }

                if (!enumCases.TryGetValue(enumType, out var enumCase))
                {
                    enumCase = (
                        new HashSet<string>(expectedValues, StringComparer.Ordinal),
                        []
                    );
                    enumCases.Add(enumType, enumCase);
                }
                else if (!enumCase.Values.SetEquals(expectedValues))
                {
                    errors.Add(
                        $"{path}: enum wire values differ from other uses of "
                            + $"'{enumType.FullName}'."
                    );
                }

                enumCase.Paths.Add(path);
            }
        }

        var publicEnums = ContractMappings
            .ContractsAssembly.GetExportedTypes()
            .Where(type => type.IsEnum)
            .ToHashSet();
        foreach (var uncoveredEnum in publicEnums.Except(enumCases.Keys))
        {
            errors.Add(
                $".NET enum '{uncoveredEnum.FullName}' is not exercised by an OpenAPI enum."
            );
        }

        foreach (var (enumType, enumCase) in enumCases)
        {
            var context = string.Join(", ", enumCase.Paths.Order(StringComparer.Ordinal));
            var actualValues = new HashSet<string>(StringComparer.Ordinal);

            foreach (var value in Enum.GetValues(enumType).Cast<object>())
            {
                try
                {
                    var json = JsonSerializer.Serialize(value, enumType);
                    var wireValue = JsonSerializer.Deserialize<string>(json);
                    if (wireValue is null)
                    {
                        errors.Add(
                            $"{context}: '{enumType.FullName}' serialized to non-string JSON {json}."
                        );
                    }
                    else
                    {
                        actualValues.Add(wireValue);
                    }
                }
                catch (Exception exception)
                {
                    errors.Add(
                        $"{context}: failed to serialize '{enumType.FullName}': "
                            + exception.Message
                    );
                }
            }

            if (!actualValues.SetEquals(enumCase.Values))
            {
                errors.Add(
                    $"{context}: '{enumType.FullName}' serializes as "
                        + $"{FormatValues(actualValues)}, expected "
                        + $"{FormatValues(enumCase.Values)}."
                );
            }

            foreach (var wireValue in enumCase.Values)
            {
                try
                {
                    var value = JsonSerializer.Deserialize(
                        JsonSerializer.Serialize(wireValue),
                        enumType
                    );
                    var roundTrip = JsonSerializer.Deserialize<string>(
                        JsonSerializer.Serialize(value, enumType)
                    );
                    if (roundTrip != wireValue)
                    {
                        errors.Add(
                            $"{context}: '{enumType.FullName}' wire value '{wireValue}' "
                                + $"round-tripped as '{roundTrip}'."
                        );
                    }
                }
                catch (Exception exception)
                {
                    errors.Add(
                        $"{context}: '{enumType.FullName}' could not read wire value "
                            + $"'{wireValue}': {exception.Message}"
                    );
                }
            }

            try
            {
                JsonSerializer.Deserialize("\"__UNKNOWN_OPENAPI_ENUM_VALUE__\"", enumType);
                errors.Add(
                    $"{context}: '{enumType.FullName}' accepted an unknown string value."
                );
            }
            catch (JsonException)
            {
                // Unknown string values are intentionally rejected.
            }
        }

        AssertNoErrors("Enum wire-value parity failures", errors);
    }

    private static void CompareObjectComponent(
        string componentName,
        JsonElement schema,
        Type contractType,
        ICollection<string> errors,
        bool requireAnalyzeTickerDecimals = false,
        ICollection<string>? warnings = null,
        ISet<string>? observedKnownNullabilityMismatches = null
    )
    {
        var schemaTypeName =
            schema.TryGetProperty("type", out var schemaType)
            && schemaType.ValueKind == JsonValueKind.String
                ? schemaType.GetString()
                : null;
        if (schemaTypeName != "object")
        {
            errors.Add(
                $"{componentName}: expected an OpenAPI object schema, found "
                    + $"'{schemaTypeName ?? "<missing>"}'."
            );
            return;
        }

        var properties = GetPropertiesByJsonName(contractType, errors);
        var serializerProperties = JsonSerializerOptions
            .Default.GetTypeInfo(contractType)
            .Properties.ToDictionary(property => property.Name, StringComparer.Ordinal);
        var schemaProperties = schema
            .GetProperty("properties")
            .EnumerateObject()
            .ToDictionary(property => property.Name, property => property.Value);
        foreach (
            var missing in schemaProperties.Keys.Except(
                properties.Keys,
                StringComparer.Ordinal
            )
        )
        {
            errors.Add(
                $"{componentName}.{missing}: OpenAPI property has no .NET property."
            );
        }

        foreach (
            var extra in properties.Keys.Except(
                schemaProperties.Keys,
                StringComparer.Ordinal
            )
        )
        {
            errors.Add(
                $"{componentName}.{extra}: .NET property is absent from OpenAPI."
            );
        }

        foreach (var (jsonName, property) in properties)
        {
            if (!schemaProperties.TryGetValue(jsonName, out var propertySchema))
            {
                continue;
            }

            var path = $"{componentName}.{jsonName}";
            var isNullable =
                Nullable.GetUnderlyingType(property.PropertyType) is not null
                || Nullability.Create(property).ReadState == NullabilityState.Nullable;
            var openApiNullable = OpenApiContract.AllowsNull(propertySchema);
            if (
                isNullable
                && serializerProperties.TryGetValue(jsonName, out var serializerProperty)
                && serializerProperty.IsRequired
            )
            {
                errors.Add(
                    $"{path}: nullable members must allow omission from null-excluding API responses."
                );
            }

            if (
                !UsesSharedEnvelopeNullability(property)
                && isNullable != openApiNullable
            )
            {
                if (
                    KnownNullabilityMismatches.TryGetValue(
                        path,
                        out var knownMismatch
                    )
                    && knownMismatch.DotNetNullable == isNullable
                    && knownMismatch.OpenApiNullable == openApiNullable
                )
                {
                    observedKnownNullabilityMismatches?.Add(path);
                    warnings?.Add(
                        $"{path}: .NET nullable={isNullable}, "
                            + $"OpenAPI nullable={openApiNullable}; "
                            + "accepted by the explicit compatibility allowlist."
                    );
                }
                else
                {
                    errors.Add(
                        $"{path}: .NET nullable={isNullable}, "
                            + $"OpenAPI nullable={openApiNullable}."
                    );
                }
            }

            if (IsSharedUntypedExtra(property))
            {
                CompareSharedUntypedExtra(
                    path,
                    propertySchema,
                    property.PropertyType,
                    errors
                );
            }
            else
            {
                ComparePropertyType(
                    path,
                    propertySchema,
                    property.PropertyType,
                    errors,
                    requireAnalyzeTickerDecimals
                );
            }
        }
    }

    private static Dictionary<string, PropertyInfo> GetPropertiesByJsonName(
        Type contractType,
        ICollection<string> errors
    )
    {
        var properties = new Dictionary<string, PropertyInfo>(StringComparer.Ordinal);

        foreach (
            var property in contractType.GetProperties(
                BindingFlags.Instance | BindingFlags.Public
            )
        )
        {
            if (
                property.GetCustomAttribute<JsonIgnoreAttribute>(inherit: true)
                    ?.Condition == JsonIgnoreCondition.Always
                || IsSharedDebugInfo(property)
            )
            {
                continue;
            }

            var attribute = property.GetCustomAttribute<JsonPropertyNameAttribute>(
                inherit: true
            );
            if (attribute is null)
            {
                errors.Add(
                    $"{contractType.FullName}.{property.Name}: public serialized property "
                        + "has no JsonPropertyNameAttribute."
                );
                continue;
            }

            if (!properties.TryAdd(attribute.Name, property))
            {
                var existing = properties[attribute.Name];
                if (IsSharedUntypedExtra(existing))
                {
                    properties[attribute.Name] = property;
                    continue;
                }

                if (IsSharedUntypedExtra(property))
                {
                    continue;
                }

                errors.Add(
                    $"{contractType.FullName}: duplicate JSON property name "
                        + $"'{attribute.Name}'."
                );
            }
        }

        return properties;
    }

    private static bool UsesSharedEnvelopeNullability(PropertyInfo property) =>
        property.DeclaringType == typeof(ApiResp)
        && property.Name == nameof(ApiResp.Message);

    private static bool IsSharedUntypedExtra(PropertyInfo property) =>
        property.DeclaringType == typeof(ApiResp)
        && property.Name == nameof(ApiResp.Extra);

    private static bool IsSharedDebugInfo(PropertyInfo property) =>
        property.DeclaringType == typeof(ApiResp)
        && property.Name == nameof(ApiResp.DebugInfo);

    private static void CompareSharedUntypedExtra(
        string path,
        JsonElement schema,
        Type propertyType,
        ICollection<string> errors
    )
    {
        var alternatives = OpenApiContract.GetNonNullAlternatives(schema);
        var isUntypedJson =
            alternatives.Count == 1
            && alternatives[0].ValueKind == JsonValueKind.Object
            && !alternatives[0].EnumerateObject().Any();

        if (!isUntypedJson)
        {
            errors.Add($"{path}: shared ApiResp.Extra no longer maps to untyped JSON.");
        }

        CompareExpectedType(path, typeof(object), propertyType, errors);
    }

    private static void ComparePropertyType(
        string path,
        JsonElement schema,
        Type propertyType,
        ICollection<string> errors,
        bool requireAnalyzeTickerDecimals
    )
    {
        var actualType = Nullable.GetUnderlyingType(propertyType) ?? propertyType;
        var alternatives = OpenApiContract.GetNonNullAlternatives(schema);
        if (alternatives.Count != 1)
        {
            errors.Add(
                $"{path}: unsupported OpenAPI union with {alternatives.Count} "
                    + "non-null alternatives."
            );
            return;
        }

        schema = alternatives[0];

        if (schema.TryGetProperty("oneOf", out var union))
        {
            var references = OpenApiContract.GetSchemaReferences(union);
            var expectedReferences = new HashSet<string>(StringComparer.Ordinal)
            {
                "PortfolioConstruction",
                "PortfolioReview",
            };
            if (
                actualType != typeof(IPortfolioAnalysisResult)
                || !references.SetEquals(expectedReferences)
            )
            {
                errors.Add(
                    $"{path}: discriminated union is '{FormatType(actualType)}' over "
                        + $"{FormatValues(references)}, expected "
                        + $"'{typeof(IPortfolioAnalysisResult).FullName}' over "
                        + $"{FormatValues(expectedReferences)}."
                );
            }

            if (
                !schema.TryGetProperty("discriminator", out var discriminator)
                || discriminator.GetProperty("propertyName").GetString() != "result_type"
            )
            {
                errors.Add(
                    $"{path}: portfolio union discriminator must be 'result_type'."
                );
            }

            return;
        }

        if (schema.TryGetProperty("$ref", out var reference))
        {
            var componentName = reference.GetString()!.Split('/')[^1];
            CompareExpectedType(
                path,
                ContractMappings.ResolveComponentType(componentName),
                actualType,
                errors
            );
            return;
        }

        var enumValues = OpenApiContract.GetEnumStrings(schema);
        if (enumValues.Count > 0)
        {
            if (!actualType.IsEnum)
            {
                errors.Add(
                    $"{path}: OpenAPI enum maps to '{FormatType(actualType)}', "
                        + "expected a .NET enum."
                );
            }

            return;
        }

        if (!schema.TryGetProperty("type", out var typeElement))
        {
            CompareExpectedType(path, typeof(JsonElement), actualType, errors);
            return;
        }

        switch (typeElement.GetString())
        {
            case "array":
                if (
                    !actualType.IsGenericType
                    || actualType.GetGenericTypeDefinition() != typeof(IReadOnlyList<>)
                )
                {
                    errors.Add(
                        $"{path}: OpenAPI array maps to '{FormatType(actualType)}', "
                            + "expected IReadOnlyList<T>."
                    );
                    return;
                }

                ComparePropertyType(
                    $"{path}[]",
                    schema.GetProperty("items"),
                    actualType.GetGenericArguments()[0],
                    errors,
                    requireAnalyzeTickerDecimals
                );
                break;
            case "boolean":
                CompareExpectedType(path, typeof(bool), actualType, errors);
                break;
            case "integer":
                var integerFormat =
                    schema.TryGetProperty("format", out var integerFormatElement)
                        ? integerFormatElement.GetString()
                        : null;
                var expectedIntegerType =
                    integerFormat == "int64" || UnformattedInt64Properties.Contains(path)
                        ? typeof(long)
                        : typeof(int);
                CompareExpectedType(path, expectedIntegerType, actualType, errors);
                break;
            case "number":
                var componentName = path.Split('.', 2)[0];
                if (
                    requireAnalyzeTickerDecimals
                    && AnalyzeTickerDecimalComponents.Contains(componentName)
                )
                {
                    CompareExpectedType(path, typeof(decimal), actualType, errors);
                }
                else if (actualType != typeof(decimal) && actualType != typeof(double))
                {
                    errors.Add(
                        $"{path}: .NET type is '{FormatType(actualType)}', "
                            + "expected System.Decimal or System.Double for an OpenAPI number."
                    );
                }
                break;
            case "object":
                if (!schema.TryGetProperty("additionalProperties", out var valueSchema))
                {
                    errors.Add(
                        $"{path}: unsupported inline OpenAPI object without "
                            + "additionalProperties."
                    );
                    return;
                }

                if (
                    !actualType.IsGenericType
                    || actualType.GetGenericTypeDefinition()
                        != typeof(IReadOnlyDictionary<,>)
                    || actualType.GetGenericArguments()[0] != typeof(string)
                )
                {
                    errors.Add(
                        $"{path}: OpenAPI string-keyed object maps to "
                            + $"'{FormatType(actualType)}', expected "
                            + "IReadOnlyDictionary<string, TValue>."
                    );
                    return;
                }

                ComparePropertyType(
                    $"{path}{{value}}",
                    valueSchema,
                    actualType.GetGenericArguments()[1],
                    errors,
                    requireAnalyzeTickerDecimals
                );
                break;
            case "string":
                var format =
                    schema.TryGetProperty("format", out var formatElement)
                        ? formatElement.GetString()
                        : null;
                var expectedStringType = format switch
                {
                    "date" => typeof(DateOnly),
                    "date-time" => typeof(DateTimeOffset),
                    "uri" => typeof(Uri),
                    null => typeof(string),
                    _ => null,
                };

                if (expectedStringType is null)
                {
                    errors.Add($"{path}: unsupported OpenAPI string format '{format}'.");
                }
                else
                {
                    CompareExpectedType(path, expectedStringType, actualType, errors);
                }

                break;
            default:
                errors.Add(
                    $"{path}: unsupported OpenAPI type '{typeElement.GetString()}'."
                );
                break;
        }
    }

    private static void CompareExpectedType(
        string path,
        Type expected,
        Type actual,
        ICollection<string> errors
    )
    {
        if (expected != actual)
        {
            errors.Add(
                $"{path}: .NET type is '{FormatType(actual)}', "
                    + $"expected '{FormatType(expected)}'."
            );
        }
    }

    private static IReadOnlySet<string> GetTransitiveComponents(
        IEnumerable<string> rootComponents
    )
    {
        var components = new HashSet<string>(StringComparer.Ordinal);
        var pending = new Queue<string>(rootComponents);

        while (pending.TryDequeue(out var componentName))
        {
            if (!components.Add(componentName))
            {
                continue;
            }

            foreach (
                var reference in OpenApiContract.GetSchemaReferences(
                    OpenApiContract.GetSchema(componentName)
                )
            )
            {
                pending.Enqueue(reference);
            }
        }

        return components;
    }

    private static void AssertNoErrors(string heading, IReadOnlyCollection<string> errors)
    {
        Assert.True(
            errors.Count == 0,
            heading
                + ":"
                + Environment.NewLine
                + string.Join(Environment.NewLine, errors.Select(error => $"- {error}"))
        );
    }

    private static string FormatType(Type type) => type.FullName ?? type.Name;

    private static string FormatValues(IEnumerable<string> values)
    {
        var materialized = values.Order(StringComparer.Ordinal).ToArray();
        return materialized.Length == 0 ? "<none>" : string.Join(", ", materialized);
    }
}
