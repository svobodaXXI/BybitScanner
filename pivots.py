"""
pivots.py

Поиск Pivot High / Pivot Low.

Ответственность:
- анализ локальных экстремумов;
- подготовка точек для Geometry Engine.

Не отвечает за:
- торговые решения;
- сигналы;
- Telegram.
"""


def confirmed_equal_extrema(values, side, left=3, right=3):
    """Last index of each contiguous equal-price, strictly bounded turn.

    All right-hand candles must already exist in values. A plateau is
    one extremum, never two. Ordinary singleton pivots are not returned.
    """
    if side not in ("high", "low") or left < 1 or right < 1:
        return []
    sign = 1 if side == "high" else -1
    result = []
    i = 0
    while i < len(values):
        j = i
        while j+1 < len(values) and values[j+1] == values[i]:
            j += 1
        if (j > i and i >= left and j+right < len(values)
                and all(sign*(values[i]-v) > 0 for v in values[i-left:i])
                and all(sign*(values[i]-v) > 0 for v in values[j+1:j+right+1])):
            result.append({"index":j,"price":float(values[j]),"type":side})
        i = j+1
    return result


def find_pivots(df, left=3, right=3, min_change=0.003, include_equal=False):

    highs = []
    lows = []

    if df is None or df.empty:
        return [], []


    # дополнительная очистка входных данных
    required = [
        "high",
        "low"
    ]

    for col in required:

        if col not in df.columns:
            return [], []

        df[col] = df[col].apply(
            lambda x: float(x)
            if x is not None
            else None
        )


    df = df.dropna(
        subset=required
    ).reset_index(drop=True)


    # Column arrays: the same values and comparisons as the former per-row
    # df.loc slices (identical output), without pandas indexing per candle.
    high_values = df["high"].to_numpy()
    low_values = df["low"].to_numpy()

    for i in range(left, len(df) - right):

        high = high_values[i]
        low = low_values[i]


        if (
            high > high_values[i-left:i].max()
            and high > high_values[i+1:i+right+1].max()
        ):

            highs.append({
                "index": i,
                "price": high,
                "type": "high"
            })


        if (
            low < low_values[i-left:i].min()
            and low < low_values[i+1:i+right+1].min()
        ):

            lows.append({
                "index": i,
                "price": low,
                "type": "low"
            })


    if include_equal:
        highs = sorted(highs + confirmed_equal_extrema(high_values, "high", left, right),
                       key=lambda p:p["index"])
        lows = sorted(lows + confirmed_equal_extrema(low_values, "low", left, right),
                      key=lambda p:p["index"])

    return (
        filter_pivots(highs, min_change),
        filter_pivots(lows, min_change)
    )



def filter_pivots(points, min_change):

    if not points:
        return []


    result = [
        points[0]
    ]

    last_price = points[0]["price"]


    for p in points[1:]:

        if last_price == 0:
            continue


        change = abs(
            p["price"] - last_price
        ) / last_price


        if change >= min_change:

            result.append(p)
            last_price = p["price"]


    return result