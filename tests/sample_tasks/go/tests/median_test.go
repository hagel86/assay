package gosample

import (
	"errors"
	"testing"

	"github.com/google/go-cmp/cmp"
	"github.com/google/go-cmp/cmp/cmpopts"
)

// Floats compared within 1e-9: the helpers' arithmetic is exact for the values
// below, but the comparison should not depend on the last bit of the division.
var near = cmpopts.EquateApprox(0, 1e-9)

func TestMedianOfOddSizedSliceIsTheMiddleValue(t *testing.T) {
	got, err := Median([]float64{3, 1, 2})
	if err != nil {
		t.Fatalf("Median([3 1 2]) returned an error: %v", err)
	}
	if diff := cmp.Diff(2.0, got, near); diff != "" {
		t.Errorf("Median([3 1 2]) (-want +got):\n%s", diff)
	}
}

func TestMedianAveragesTheMiddlePairOnEvenSizedSlice(t *testing.T) {
	got, err := Median([]float64{1, 2, 3, 4})
	if err != nil {
		t.Fatalf("Median([1 2 3 4]) returned an error: %v", err)
	}
	if diff := cmp.Diff(2.5, got, near); diff != "" {
		t.Errorf("Median([1 2 3 4]) (-want +got):\n%s", diff)
	}
}

func TestMedianOfTwoValuesIsTheirMean(t *testing.T) {
	got, err := Median([]float64{10, 20})
	if err != nil {
		t.Fatalf("Median([10 20]) returned an error: %v", err)
	}
	if diff := cmp.Diff(15.0, got, near); diff != "" {
		t.Errorf("Median([10 20]) (-want +got):\n%s", diff)
	}
}

func TestMedianKeepsTheMiddlePairWhenItIsEqual(t *testing.T) {
	got, err := Median([]float64{1, 2, 2, 3})
	if err != nil {
		t.Fatalf("Median([1 2 2 3]) returned an error: %v", err)
	}
	if diff := cmp.Diff(2.0, got, near); diff != "" {
		t.Errorf("Median([1 2 2 3]) (-want +got):\n%s", diff)
	}
}

func TestMedianErrorsOnAnEmptySlice(t *testing.T) {
	got, err := Median(nil)
	if !errors.Is(err, ErrEmpty) {
		t.Fatalf("Median(nil) error = %v, want ErrEmpty", err)
	}
	if got != 0 {
		t.Errorf("Median(nil) = %v, want 0 alongside the error", got)
	}
}

func TestMeanAveragesEveryValue(t *testing.T) {
	got, err := Mean([]float64{1, 2, 4})
	if err != nil {
		t.Fatalf("Mean([1 2 4]) returned an error: %v", err)
	}
	if diff := cmp.Diff(7.0/3.0, got, near); diff != "" {
		t.Errorf("Mean([1 2 4]) (-want +got):\n%s", diff)
	}
}

func TestMeanErrorsOnAnEmptySlice(t *testing.T) {
	got, err := Mean(nil)
	if !errors.Is(err, ErrEmpty) {
		t.Fatalf("Mean(nil) error = %v, want ErrEmpty", err)
	}
	if got != 0 {
		t.Errorf("Mean(nil) = %v, want 0 alongside the error", got)
	}
}
