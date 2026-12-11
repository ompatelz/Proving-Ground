def neg(x):
    return -x


def clamp(x, low, high):
    return max(low, min(x, high))


class Scale:
    def double(self, x):
        return x * 2
