//! What `leap_year` and `days_in_month` have to answer.

use caldate::{days_in_month, leap_year};

// pass_to_pass: these hold at the base commit.

#[test]
fn an_ordinary_leap_year_is_divisible_by_four() {
    assert!(leap_year(1996));
    assert!(leap_year(2024));
}

#[test]
fn a_common_year_is_not_a_leap_year() {
    assert!(!leap_year(2023));
    assert!(!leap_year(1999));
}

#[test]
fn a_century_year_not_divisible_by_400_is_common() {
    assert!(!leap_year(1900));
    assert!(!leap_year(2100));
}

#[test]
fn february_of_an_ordinary_leap_year_has_29_days() {
    assert_eq!(days_in_month(1996, 2), Some(29));
    assert_eq!(days_in_month(2024, 2), Some(29));
}

#[test]
fn february_of_a_century_common_year_has_28_days() {
    assert_eq!(days_in_month(1900, 2), Some(28));
    assert_eq!(days_in_month(2100, 2), Some(28));
}

#[test]
fn the_other_months_keep_their_lengths() {
    assert_eq!(days_in_month(2023, 1), Some(31));
    assert_eq!(days_in_month(2023, 4), Some(30));
    assert_eq!(days_in_month(2023, 13), None);
}

// fail_to_pass: these fail at the base commit.

#[test]
fn a_year_divisible_by_400_is_a_leap_year() {
    assert!(leap_year(2000));
}

#[test]
fn every_fourth_century_is_a_leap_year() {
    assert!(leap_year(2400));
}

#[test]
fn february_of_a_400th_year_has_29_days() {
    assert_eq!(days_in_month(2000, 2), Some(29));
}
