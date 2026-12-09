namespace Assay.Sample;

/// <summary>Small integer statistics.</summary>
public static class Stats
{
    /// <summary>The arithmetic mean, or zero for an empty list.</summary>
    public static double Mean(int[] values)
    {
        ArgumentNullException.ThrowIfNull(values);
        if (values.Length == 0)
        {
            return 0.0;
        }

        long total = 0;
        foreach (int value in values)
        {
            total += value;
        }

        return (double)total / values.Length;
    }

    /// <summary>The median: the middle value of an odd-length list, and the mean of the
    /// two middle values of an even-length one; zero for an empty list.</summary>
    public static double Median(int[] values)
    {
        ArgumentNullException.ThrowIfNull(values);
        if (values.Length == 0)
        {
            return 0.0;
        }

        int[] sorted = (int[])values.Clone();
        Array.Sort(sorted);
        int middle = sorted.Length / 2;
        if (sorted.Length % 2 == 1)
        {
            return sorted[middle];
        }

        return (sorted[middle - 1] + sorted[middle]) / 2.0;
    }
}
