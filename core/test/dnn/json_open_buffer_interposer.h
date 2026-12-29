/**
 *  Copyright 2026 Lusoris
 *  SPDX-License-Identifier: EUPL-1.2
 *
 *  Interposer for json_open_buffer() in the test_tiny_model_verify target.
 *  core/test/dnn/meson.build compiles that target with
 *  -Djson_open_buffer=vmafx_test_json_open_buffer, so model_loader.c calls this
 *  function; test_tiny_model_verify.c defines it and forwards to the real one.
 */

#ifndef VMAF_TEST_DNN_JSON_OPEN_BUFFER_INTERPOSER_H_
#define VMAF_TEST_DNN_JSON_OPEN_BUFFER_INTERPOSER_H_

#include <stddef.h>

#include "pdjson.h"

void vmafx_test_json_open_buffer(json_stream *stream, const void *buffer, size_t size);

#endif /* VMAF_TEST_DNN_JSON_OPEN_BUFFER_INTERPOSER_H_ */
