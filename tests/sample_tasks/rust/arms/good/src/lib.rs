//! Proleptic Gregorian calendar helpers: leap years and the days in a month.

/// Whether `year` is a leap year in the proleptic Gregorian calendar: every year
/// divisible by 4 is a leap year, except that a century year is a leap year only when
/// it is also divisible by 400, so 1900 is a common year and 2000 is a leap year.
#[must_use]
pub fn leap_year(year: i64) -> bool {
    year % 4 == 0 && (year % 100 != 0 || year % 400 == 0)
}

/// The days in `month` (1-based) of `year`, or `None` when `month` is not a month.
/// February has 29 days in a leap year and 28 in a common one.
#[must_use]
pub fn days_in_month(year: i64, month: u32) -> Option<u32> {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => Some(31),
        4 | 6 | 9 | 11 => Some(30),
        2 => Some(if leap_year(year) { 29 } else { 28 }),
        _ => None,
    }
}
