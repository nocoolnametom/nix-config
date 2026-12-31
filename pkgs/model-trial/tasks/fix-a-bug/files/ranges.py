"""Page ranges such as "1-3,7": parsing, and writing them back."""


def parse(text):
    pages = set()
    for part in text.split(","):
        first, _, last = part.strip().partition("-")
        pages.update(range(int(first), int(last or first)))
    return sorted(pages)


def write(pages):
    runs = []
    for page in sorted(set(pages)):
        if runs and page == runs[-1][1] + 1:
            runs[-1][1] = page
        else:
            runs.append([page, page])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)
