// Package gosample holds the small statistics helpers this sample task grades.
package gosample

import (
	"errors"
	"sort"
)

// ErrEmpty is returned when the slice has no values.
var ErrEmpty = errors.New("no values")

// Median returns the median of values: the middle value of the sorted slice when
// it holds an odd number of values, and the mean of the two middle values when it
// holds an even one.
func Median(values []float64) (float64, error) {
	if len(values) == 0 {
		return 0, ErrEmpty
	}
	sorted := make([]float64, len(values))
	copy(sorted, values)
	sort.Float64s(sorted)
	mid := len(sorted) / 2
	if len(sorted)%2 == 1 {
		return sorted[mid], nil
	}
	return (sorted[mid-1] + sorted[mid]) / 2, nil
}
