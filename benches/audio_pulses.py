import math
RATE = 48000
BURST = tuple(round(16384 * math.sin(math.tau * i / 48)) for i in range(480))
