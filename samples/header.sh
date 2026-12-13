#!/bin/bash
export F="$0"
tail -c+@OFFSET@ "$0"|bash
exit
