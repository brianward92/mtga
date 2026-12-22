# Seven forecasts for Nauctis

How often will we predict the card a drafter takes? Before we have
seen anyone draft Nauctis, our guess is 55.85% of all picks in
the first nineteen days. What if we have seen a week's drafts?
We expect to get about ten more picks right in a hundred.

[The seven forecasts](forecast.csv) give the numbers we will score.
Rows (a) through (f) are the [six forecasts we made on December 17](https://github.com/brianward92/mtga/blob/478506df47720b46d74776013a2fd3180ff9399e/paper/data/oos/t9_nau_forecast.csv),
expressed in percent or percentage points. In (g) we predict a gain
of 9.72 percentage points. Here we compare the two models on the
same picks on days 8 through 19 and omit picks with only one choice.
Adding 9.72 to 55.85 would mix up the two samples.

## How we will score them

Take the first public [17Lands](https://www.17lands.com/public_datasets)
file covering at least nineteen calendar days of Premier Draft.
Day one is the first date of Premier Draft in the file. A missing
day counts toward the nineteen. If no file qualifies by April 30,
2027, use the latest file public then and give its dates. Report
every row, including any we cannot score.

1. Score (a) through (e) with the August 2026 DraftFM and the
   player categories in the file. Include forced picks in (a)
   through (d). Use the available dates in each week. In (d) compare
   drafters in the categories of at least 55% wins and 100 games
   with all drafters. In (e) subtract agreement from the mean
   probability of the model's first choice. Use the whole file and
   omit picks with only one distinct card on offer.
2. For (f) we need a separate ranking of the cards in Nauctis.
   We have yet to make it. Publish it before play begins on MTG
   Arena and record the time and SHA-256 digest. Otherwise leave
   (f) unscored. Use the first pick of the first pack in each draft
   in the whole file. Report coverage and ties and score the
   rarest-card rule on the same packs.
3. Report (a) through (f) before fitting anything on Nauctis. For
   (g) add a constant to each card's score. Estimate the constants
   on days 1 through 7 by maximizing the sum of log probabilities
   of the observed choices less half the sum of squared constants.
   Use all cards, including basic lands. Omit forced picks both in
   estimation and on days 8 through 19.

Each expansion gets equal weight. Each 80% interval applies to one
row. Round the result to two decimal places and count either endpoint
as a hit. We have only two earlier rankings, so (f) has no interval.

Data from [17Lands.com](https://www.17lands.com/public_datasets)
([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)).
