using Assay.Sample;
using Xunit;

namespace Assay.Sample.Tests;

public class StatsTests
{
    [Fact]
    public void Mean_OfIntegers_ReturnsAverage()
    {
        Assert.Equal(3.0, Stats.Mean(new[] { 2, 3, 4 }));
    }

    [Fact]
    public void Mean_OfEmptyList_ReturnsZero()
    {
        Assert.Equal(0.0, Stats.Mean(Array.Empty<int>()));
    }

    [Fact]
    public void Median_OfOddLengthList_ReturnsMiddleValue()
    {
        Assert.Equal(3.0, Stats.Median(new[] { 5, 1, 3 }));
    }

    [Fact]
    public void Median_OfEvenLengthList_ReturnsMeanOfMiddleTwo()
    {
        Assert.Equal(2.5, Stats.Median(new[] { 1, 2, 3, 4 }));
    }

    [Fact]
    public void Median_OfEvenLengthList_IsOrderIndependent()
    {
        Assert.Equal(4.5, Stats.Median(new[] { 3, 7, 2, 6 }));
    }
}
