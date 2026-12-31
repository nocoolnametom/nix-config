from ranges import parse, write

assert parse("1-3,7") == [1, 2, 3, 7]
assert parse("4") == [4]
assert write([7, 1, 2, 3]) == "1-3,7"
assert write(parse("2-5, 9-10")) == "2-5,9-10"
print("ok")
