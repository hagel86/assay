package com.example.farewell;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

class FarewellServiceTest {
    private final FarewellService service = new FarewellService();

    @Test
    void bids_farewell_by_name() {
        assertEquals("Goodbye, Ada.", service.farewell("Ada"));
    }
}
